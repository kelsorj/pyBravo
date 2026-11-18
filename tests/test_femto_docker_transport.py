"""Exercise the local Docker boundary with real Unix sockets and bounded peers."""

import io
import json
import socket
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from experimental.femto_macos import docker_transport as transport


def deadline():
    return time.monotonic() + 3


def response(body=b"{}", status="200 OK", headers=None):
    fields = {"Content-Length": str(len(body)), **(headers or {})}
    head = "HTTP/1.1 " + status + "\r\n"
    return (head + "".join(f"{key}: {value}\r\n" for key, value in fields.items()) + "\r\n").encode() + body


def mux(data, channel=1):
    return bytes([channel, 0, 0, 0]) + struct.pack(">I", len(data)) + data


def receive_request(connection):
    header = bytearray()
    while not header.endswith(b"\r\n\r\n"):
        part = connection.recv(1)
        if not part:
            raise EOFError("client closed before HTTP request")
        header.extend(part)
    lines = header.decode().split("\r\n")
    fields = dict(line.split(": ", 1) for line in lines[1:] if line)
    size = int(fields["Content-Length"])
    body = bytearray()
    while len(body) < size:
        body.extend(connection.recv(size - len(body)))
    return lines[0], fields, bytes(body)


@contextmanager
def unix_peer(*replies):
    """One request per connection; handlers can inspect the actual API request."""
    with tempfile.TemporaryDirectory(prefix="femto-peer-") as folder:
        path = str(Path(folder) / "docker.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(2)
        listener.settimeout(2)
        requests, failures = [], []

        def serve():
            try:
                for reply in replies:
                    with listener.accept()[0] as connection:
                        connection.settimeout(2)
                        request = receive_request(connection)
                        requests.append(request)
                        if callable(reply):
                            reply(connection, request)
                        else:
                            connection.sendall(reply)
            except Exception as exc:
                failures.append(exc)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield transport.DockerUnixClient("unix://" + path), requests
        finally:
            thread.join(timeout=3)
            listener.close()
            assert not thread.is_alive(), "fake Docker peer did not complete"
            assert failures == []


@contextmanager
def socket_stream(data=None, events=()):
    client, peer = socket.socketpair()
    client.setblocking(False)
    stream = transport.DockerStream(transport._Wire(client, events), "a" * 64)
    sender = None
    if data is not None:
        def send_payload():
            try:
                peer.sendall(data)
                peer.shutdown(socket.SHUT_WR)
            except OSError:
                pass  # A rejection may close the stream before all bytes are sent.
        sender = threading.Thread(target=send_payload, daemon=True)
        sender.start()
    try:
        yield stream, peer
    finally:
        stream.close()
        peer.close()
        if sender is not None:
            sender.join(timeout=1)
            assert not sender.is_alive()


def spy_on_buffer_tuning(monkeypatch, rejected=()):
    """Keep real local I/O while simulating OS rejection of selected socket hints."""
    calls = []

    class TuningSocket(socket.socket):
        def setsockopt(self, level, option, value):
            calls.append((level, option, value))
            if option in rejected:
                raise OSError("Socket buffer size is unsupported")
            return super().setsockopt(level, option, value)

    monkeypatch.setattr(transport, "socket", SimpleNamespace(**{**vars(socket), "socket": TuningSocket}))
    return calls


def test_http_request_tunes_both_socket_buffers_without_changing_request_bytes(monkeypatch):
    calls = spy_on_buffer_tuning(monkeypatch)
    with unix_peer(response(b'{"alive":true}')) as (client, seen):
        assert client.json("POST", "/probe", deadline(), data={"frame": 7}) == {"alive": True}

    assert calls == [(socket.SOL_SOCKET, socket.SO_SNDBUF, transport.SOCKET_BUFFER_BYTES),
                     (socket.SOL_SOCKET, socket.SO_RCVBUF, transport.SOCKET_BUFFER_BYTES)]
    assert seen[0][0] == "POST /v1.45/probe HTTP/1.1"
    assert json.loads(seen[0][2]) == {"frame": 7}


@pytest.mark.parametrize("rejected", [(socket.SO_SNDBUF,), (socket.SO_RCVBUF,),
                                     (socket.SO_SNDBUF, socket.SO_RCVBUF)])
def test_unsupported_buffer_hint_preserves_http_and_attempts_other_direction(monkeypatch, rejected):
    calls = spy_on_buffer_tuning(monkeypatch, rejected)
    with unix_peer(response(b'{"alive":true}')) as (client, _):
        assert client.json("GET", "/probe", deadline()) == {"alive": True}

    assert calls == [(socket.SOL_SOCKET, socket.SO_SNDBUF, transport.SOCKET_BUFFER_BYTES),
                     (socket.SOL_SOCKET, socket.SO_RCVBUF, transport.SOCKET_BUFFER_BYTES)]


def test_unsupported_buffers_preserve_exec_upgrade_and_bidirectional_frame_bytes(monkeypatch):
    spy_on_buffer_tuning(monkeypatch, (socket.SO_SNDBUF, socket.SO_RCVBUF))
    received = []

    def exchange(connection, _request):
        connection.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: tcp\r\n\r\n" + mux(b"ready"))
        received.append(connection.recv(5, socket.MSG_WAITALL))

    with unix_peer(response(json.dumps({"Id": "a" * 64}).encode()), exchange) as (client, _):
        stream = client.exec("owned", ["worker"], deadline())
        try:
            assert stream.read(5, deadline()) == b"ready"
            stream.send(b"frame", deadline())
        finally:
            stream.close()

    assert received == [b"frame"]


def test_buffer_fallback_does_not_bypass_cancellation_on_upgraded_stream(monkeypatch):
    spy_on_buffer_tuning(monkeypatch, (socket.SO_SNDBUF, socket.SO_RCVBUF))
    cancelled = threading.Event()
    upgraded = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: tcp\r\n\r\n" + mux(b"ready")
    with unix_peer(response(json.dumps({"Id": "a" * 64}).encode()), upgraded) as (client, _):
        client.events = (cancelled,)
        stream = client.exec("owned", ["worker"], deadline())
        try:
            cancelled.set()
            with pytest.raises(transport.OperationCancelled):
                stream.read(5, deadline())
            assert stream.bytes_received == 0
        finally:
            stream.close()


def test_buffer_fallback_does_not_bypass_deadline_on_upgraded_stream(monkeypatch):
    spy_on_buffer_tuning(monkeypatch, (socket.SO_SNDBUF, socket.SO_RCVBUF))
    upgraded = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: tcp\r\n\r\n" + mux(b"ready")
    with unix_peer(response(json.dumps({"Id": "a" * 64}).encode()), upgraded) as (client, _):
        stream = client.exec("owned", ["worker"], deadline())
        try:
            with pytest.raises(TimeoutError, match="deadline"):
                stream.read(5, time.monotonic() - 1)
            assert stream.bytes_received == 0
        finally:
            stream.close()


@pytest.mark.parametrize("endpoint", ["tcp://localhost:2375", "ssh://host", "unix://relative",
                                      "unix:///tmp/socket?query", "unix:///tmp/socket#fragment",
                                      "unix:///tmp/socket\nHeader: yes", "unix:///tmp/\0socket"])
def test_transport_refuses_remote_and_ambiguous_endpoints(endpoint):
    with pytest.raises(ValueError, match="local Docker Unix socket"):
        transport.DockerUnixClient(endpoint)


def test_request_pins_api_and_reads_json_without_http_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://unreachable.invalid:9999")
    with unix_peer(response(b'{"alive":true}')) as (client, seen):
        result = client.json("POST", "/containers/create", deadline(), data={"Image": "fixed"})
    assert result == {"alive": True}
    assert seen[0][0] == "POST /v1.45/containers/create HTTP/1.1"
    assert seen[0][1]["Host"] == "docker"
    assert json.loads(seen[0][2]) == {"Image": "fixed"}


def test_chunked_response_is_reassembled_across_http_chunks():
    reply = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"
    with unix_peer(reply) as (client, _):
        assert client.request("GET", "/version", deadline()) == (200, b"abcde")


@pytest.mark.parametrize("reply,message", [
    (b"BAD 200\r\nContent-Length: 0\r\n\r\n", "Malformed"),
    (b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\ncontent-length: 0\r\n\r\n", "Ambiguous"),
    (b"HTTP/1.1 200 OK\r\nInvalid header\r\n\r\n", "Ambiguous"),
    (b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n", "bound"),
    (b"HTTP/1.1 200 OK\r\nContent-Length: 99999999\r\n\r\n", "bound"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\n", "framing"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 0\r\n\r\n", "framing"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nXYZ\r\n", "chunk size"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;ext=1\r\n", "chunk size"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nxZZ", "Malformed"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nXX", "trailers"),
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffff\r\n", "bound"),
])
def test_malformed_or_unbounded_http_responses_fail_closed(reply, message):
    with unix_peer(reply) as (client, _):
        with pytest.raises(RuntimeError, match=message):
            client.request("GET", "/version", deadline())


@pytest.mark.parametrize("reply", [b"HTTP/1.1 200", response(b"abc", headers={"Content-Length": "4"})])
def test_truncated_http_header_or_body_is_not_success(reply):
    with unix_peer(reply) as (client, _):
        with pytest.raises(EOFError):
            client.request("GET", "/version", deadline())


def test_http_header_has_size_limit():
    prefix = b"HTTP/1.1 200 OK\r\nLong: "
    reply = prefix + b"x" * (transport.MAX_HTTP_HEADER - len(prefix))
    with unix_peer(reply) as (client, _):
        with pytest.raises(RuntimeError, match="header exceeded"):
            client.request("GET", "/version", deadline())


def test_expected_missing_container_status_is_allowed_but_other_errors_include_detail():
    with unix_peer(response(b"gone", "404 Not Found"), response(b"broken", "500 Error")) as (client, _):
        assert client.request("DELETE", "/containers/owned", deadline(), allow_status=(404,)) == (404, b"gone")
        with pytest.raises(RuntimeError, match="500: broken"):
            client.request("DELETE", "/containers/owned", deadline())


def test_exec_upgrade_demultiplexes_stdout_and_stderr_and_preserves_request_body():
    identity = "b" * 64
    upgraded = b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n"
    payload = mux(b"diagnostic\n", 2) + mux(b"abc") + mux(b"") + mux(b"defgh")
    with unix_peer(response(json.dumps({"Id": identity}).encode()), upgraded + payload) as (client, seen):
        stream = client.exec("container/encoded", ["worker", "--ready"], deadline(), stdin=False)
        try:
            assert stream.read(4, deadline()) == b"abcd"
            output = bytearray(4)
            stream.read_into(memoryview(output), deadline())
            assert output == b"efgh"
            assert stream.diagnostics() == "diagnostic\n"
            assert stream.bytes_received == 8
        finally:
            stream.close()
    assert seen[0][0] == "POST /v1.45/containers/container%2Fencoded/exec HTTP/1.1"
    assert json.loads(seen[0][2]) == {"AttachStdin": False, "AttachStdout": True,
                                      "AttachStderr": True, "Tty": False, "Cmd": ["worker", "--ready"]}
    assert seen[1][1]["Connection"] == "Upgrade"
    assert json.loads(seen[1][2]) == {"Detach": False, "Tty": False}


@pytest.mark.parametrize("identity", [None, "short", "G" * 64, "../escape"])
def test_exec_refuses_invalid_identity_before_opening_second_connection(identity):
    with unix_peer(response(json.dumps({"Id": identity}).encode())) as (client, seen):
        with pytest.raises(RuntimeError, match="invalid exec identity"):
            client.exec("owned", ["worker"], deadline())
    assert len(seen) == 1


@pytest.mark.parametrize("reply", [response(b"denied", "403 Forbidden"),
                                   b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: wrong\r\n\r\n"])
def test_exec_rejected_upgrade_never_becomes_depth_stream(reply):
    with unix_peer(response(json.dumps({"Id": "a" * 64}).encode()), reply) as (client, _):
        with pytest.raises(RuntimeError, match="rejected"):
            client.exec("owned", ["worker"], deadline())


@pytest.mark.parametrize("header", [b"\x00\0\0\0" + struct.pack(">I", 1),
                                    b"\x01\x01\0\0" + struct.pack(">I", 1),
                                    b"\x01\0\0\0" + struct.pack(">I", transport.MAX_STREAM_CHUNK + 1)])
def test_invalid_multiplex_headers_are_rejected_before_payload_allocation(header):
    with socket_stream(header) as (stream, _):
        with pytest.raises(RuntimeError, match="Invalid Docker stream frame"):
            stream.read(1, deadline())


def test_fatal_docker_channel_surfaces_error_and_no_depth_bytes():
    with socket_stream(mux(b"runtime failed", 3)) as (stream, _):
        with pytest.raises(RuntimeError, match="runtime failed"):
            stream.read(1, deadline())


def test_noisy_stderr_is_drained_but_retained_diagnostics_are_bounded():
    logs = b"x" * 50000 + b"FINAL FAILURE"
    with socket_stream(mux(logs, 2) + mux(b"ok")) as (stream, _):
        assert stream.read(2, deadline()) == b"ok"
        assert len(stream.stderr) <= 16
        assert len(stream.diagnostics()) == 2000
        assert stream.diagnostics().endswith("FINAL FAILURE")


def test_collect_accepts_clean_eof_after_complete_output():
    with socket_stream(mux(b"abc") + mux(b"def")) as (stream, _):
        assert stream.collect(deadline()) == b"abcdef"


@pytest.mark.parametrize("data", [mux(b"abc") + b"\x01\0", mux(b"abc") + mux(b"stderr", 2)[:-2],
                                  mux(b"abc")[:-1]])
def test_collect_rejects_eof_inside_header_or_payload(data):
    with socket_stream(data) as (stream, _):
        with pytest.raises(EOFError):
            stream.collect(deadline())


def test_collect_rejects_output_beyond_explicit_bound():
    with socket_stream(mux(b"12345")) as (stream, _):
        with pytest.raises(RuntimeError, match="output exceeded"):
            stream.collect(deadline(), limit=4)


def test_stream_writes_exact_bytes_without_protocol_wrapping():
    with socket_stream() as (stream, peer):
        stream.send(memoryview(b"frame-header-and-body"), deadline())
        assert peer.recv(64) == b"frame-header-and-body"
        assert stream.bytes_sent == 21


class FragmentedSocket:
    """Force short OS reads/writes without replacing the protocol implementation."""

    def __init__(self, connection, *, cancel_after_read=None, fail_first_io=False):
        self.connection = connection
        self.cancel_after_read = cancel_after_read
        self.fail_first_read = self.fail_first_write = fail_first_io

    def fileno(self):
        return self.connection.fileno()

    def send(self, value):
        if self.fail_first_write:
            self.fail_first_write = False
            raise BlockingIOError()
        return self.connection.send(value[:3])

    def recv_into(self, output):
        if self.fail_first_read:
            self.fail_first_read = False
            raise BlockingIOError()
        count = self.connection.recv_into(output[:2])
        if self.cancel_after_read:
            self.cancel_after_read.set()
        return count

    def recv(self, size):
        return self.connection.recv(min(size, 3))

    def shutdown(self, how):
        self.connection.shutdown(how)

    def close(self):
        self.connection.close()


def test_short_socket_reads_reassemble_multiplex_headers_and_body():
    with socket_stream(mux(b"first") + mux(b"second")) as (stream, _):
        stream.wire.connection = FragmentedSocket(stream.wire.connection, fail_first_io=True)
        assert stream.read(11, deadline()) == b"firstsecond"
        assert stream.bytes_received == 11


def test_short_socket_writes_and_would_block_are_retried_without_duplication():
    with socket_stream() as (stream, peer):
        stream.wire.connection = FragmentedSocket(stream.wire.connection, fail_first_io=True)
        stream.send(b"acknowledged-frame", deadline())
        assert peer.recv(64) == b"acknowledged-frame"
        assert stream.bytes_sent == 18


def test_fragmented_http_header_retains_bytes_after_terminator():
    with socket_stream(b"Header: value\r\n\r\nbody") as (stream, _):
        stream.wire.connection = FragmentedSocket(stream.wire.connection)
        assert stream.wire.until(b"\r\n\r\n", 64, deadline()) == b"Header: value\r\n\r\n"
        assert stream.wire.read(4, deadline()) == b"body"


def test_cancellation_mid_header_does_not_return_a_partial_depth_response():
    event = threading.Event()
    with socket_stream(mux(b"ready"), events=(event,)) as (stream, _):
        stream.wire.connection = FragmentedSocket(stream.wire.connection, cancel_after_read=event)
        with pytest.raises(transport.OperationCancelled):
            stream.read(5, deadline())
        assert stream.bytes_received == 0


def test_blocked_stream_read_respects_deadline():
    with socket_stream() as (stream, _):
        with pytest.raises(TimeoutError, match="deadline"):
            stream.read(1, time.monotonic() + .02)


def test_blocked_stream_write_respects_deadline():
    with socket_stream() as (stream, _):
        stream.wire.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        with pytest.raises(TimeoutError, match="deadline"):
            stream.send(b"x" * (2 * 1024 * 1024), time.monotonic() + .02)


def test_cancelled_operation_is_rejected_even_when_stdout_is_buffered():
    cancelled = threading.Event()
    with socket_stream(mux(b"ready"), events=(cancelled,)) as (stream, _):
        cancelled.set()
        with pytest.raises(transport.OperationCancelled):
            stream.read(1, deadline())


def test_cancelled_write_does_not_send_frame_prefix():
    cancelled = threading.Event()
    with socket_stream(events=(cancelled,)) as (stream, peer):
        cancelled.set()
        with pytest.raises(transport.OperationCancelled):
            stream.send(b"must-not-send", deadline())
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)


def test_docker_host_uses_local_environment_without_spawning_context_command(monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/local-docker.sock")
    monkeypatch.setattr(transport.subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected context process"))
    env = transport.local_docker_environment(deadline(), ())
    assert env["DOCKER_HOST"] == "unix:///tmp/local-docker.sock"
    assert "DOCKER_CONTEXT" not in env


def test_selected_docker_context_takes_precedence_and_is_removed_from_pinned_environment(monkeypatch):
    monkeypatch.setenv("DOCKER_CONTEXT", "selected-local")
    monkeypatch.setenv("DOCKER_HOST", "tcp://ignored:2375")
    calls = []

    class Process:
        returncode = 0

        def communicate(self, timeout):
            return b"unix:///tmp/context.sock\n", b""

        def poll(self):
            return 0

    monkeypatch.setattr(transport.subprocess, "Popen", lambda command, **kw: calls.append(command) or Process())
    env = transport.local_docker_environment(deadline(), ())
    assert env["DOCKER_HOST"] == "unix:///tmp/context.sock"
    assert "DOCKER_CONTEXT" not in env
    assert calls == [["docker", "context", "inspect", "selected-local", "--format", "{{.Endpoints.docker.Host}}"]]


def test_cancelled_docker_context_process_is_killed_and_reaped(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    event = threading.Event()
    actions = []

    class Process:
        returncode = None

        def communicate(self, timeout):
            actions.append("reap")
            self.returncode = -9
            return b"", b""

        def poll(self):
            return self.returncode

        def kill(self):
            actions.append("kill")

    monkeypatch.setattr(transport.subprocess, "Popen", lambda *a, **k: Process())
    event.set()
    with pytest.raises(transport.OperationCancelled):
        transport.local_docker_environment(deadline(), (event,))
    assert actions == ["kill", "reap"]


def test_expired_context_lookup_retries_are_bounded_and_process_is_reaped(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    actions = []

    class Process:
        returncode = None

        def communicate(self, timeout):
            if self.returncode is None:
                raise subprocess.TimeoutExpired("docker", timeout)
            actions.append("reap")
            return b"", b""

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9
            actions.append("kill")

    monkeypatch.setattr(transport.subprocess, "Popen", lambda *a, **k: Process())
    with pytest.raises(TimeoutError):
        transport.local_docker_environment(time.monotonic() + .01, ())
    assert actions == ["kill", "reap"]


def archive_file(name="worker", data=b"ELF-bytes", *, kind=tarfile.REGTYPE):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.size = len(data) if kind == tarfile.REGTYPE else 0
        info.linkname = "/outside"
        archive.addfile(info, io.BytesIO(data) if info.size else None)
    return output.getvalue()


def test_runtime_upload_contains_only_named_regular_files_and_permissions():
    with unix_peer(response(b"", "200 OK")) as (client, seen):
        client.put_files("owned/id", {"worker": (b"program", 0o500), "header.h": (b"header", 0o400)}, deadline())
    assert seen[0][0] == "PUT /v1.45/containers/owned%2Fid/archive?path=/work HTTP/1.1"
    assert seen[0][1]["Content-Type"] == "application/x-tar"
    with tarfile.open(fileobj=io.BytesIO(seen[0][2]), mode="r:") as archive:
        assert archive.getnames() == ["worker", "header.h"]
        assert archive.getmember("worker").mode == 0o500
        assert archive.extractfile("worker").read() == b"program"


@pytest.mark.parametrize("name", ["../worker", "/absolute", "nested/worker", "name with spaces"])
def test_runtime_archive_rejects_paths_before_network(name):
    client = transport.DockerUnixClient("unix:///does/not/exist")
    with pytest.raises(ValueError, match="flat filenames"):
        client.put_files("owned", {name: (b"data", 0o400)}, deadline())
    with pytest.raises(ValueError, match="flat filenames"):
        client.get_file("owned", name, deadline())


def test_runtime_download_returns_exact_file_without_extracting_paths():
    with unix_peer(response(archive_file())) as (client, _):
        assert client.get_file("owned", "worker", deadline()) == b"ELF-bytes"


@pytest.mark.parametrize("payload", [archive_file("../worker"), archive_file(kind=tarfile.SYMTYPE),
                                     archive_file(data=b"too-long")])
def test_runtime_download_rejects_wrong_name_links_or_oversize(payload):
    with unix_peer(response(payload)) as (client, _):
        with pytest.raises(RuntimeError, match="Unexpected Docker runtime archive"):
            client.get_file("owned", "worker", deadline(), limit=4)
