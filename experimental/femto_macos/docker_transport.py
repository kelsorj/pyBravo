"""Bounded Docker Engine API transport over the user's local Unix socket.

The depth stream bypasses the Docker CLI's additional stdin/stdout pipes. The
container still has no network interface other than loopback. Docker's published
non-TTY exec protocol multiplexes stdout/stderr with an eight-byte header:
https://docs.docker.com/reference/api/engine/version/v1.45/
"""

from __future__ import annotations

import errno
import io
import json
import os
import re
import select
import socket
import struct
import subprocess
import tarfile
import threading
import time
from collections import deque
from urllib.parse import quote

API_VERSION = "v1.45"
MAX_HTTP_HEADER = 64 * 1024
MAX_STREAM_CHUNK = 8 * 1024 * 1024
SOCKET_BUFFER_BYTES = 256 * 1024


class OperationCancelled(RuntimeError):
    """The owning application stopped this operation."""


class TruncatedRead(EOFError):
    def __init__(self, received: int, expected: int):
        self.received, self.expected = received, expected
        super().__init__(f"Local Docker connection closed after {received}/{expected} bytes")


class CleanStreamEOF(EOFError):
    """Docker closed between complete multiplexed chunks."""


def remaining(deadline: float, events: tuple[threading.Event, ...] = ()) -> float:
    if any(event.is_set() for event in events):
        raise OperationCancelled("Depth operation was cancelled")
    value = deadline - time.monotonic()
    if value <= 0:
        raise TimeoutError("Depth operation exceeded its deadline")
    return value


def local_docker_environment(deadline: float, events: tuple[threading.Event, ...]) -> dict[str, str]:
    """Respect Docker context precedence, then pin all access to a local socket."""
    environment = dict(os.environ)
    context = environment.get("DOCKER_CONTEXT")
    endpoint = environment.get("DOCKER_HOST") if not context else None
    if not endpoint:
        command = ["docker", "context", "inspect"]
        if context:
            command.append(context)
        command.extend(["--format", "{{.Endpoints.docker.Host}}"])
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            while True:
                timeout = min(remaining(deadline, events), .1)
                try:
                    stdout, stderr = process.communicate(timeout=timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode or len(stdout) > 65536 or len(stderr) > 65536:
                raise RuntimeError("Cannot resolve the active local Docker endpoint")
            endpoint = stdout.decode("utf-8").strip()
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)
    if (not isinstance(endpoint, str) or not endpoint.startswith("unix:///")
            or any(character in endpoint for character in "\r\n\x00?#")):
        raise ValueError("Depth conversion requires a local Docker Unix socket; remote endpoints are refused")
    environment.pop("DOCKER_CONTEXT", None)
    environment["DOCKER_HOST"] = endpoint
    return environment


class _Wire:
    def __init__(self, connection: socket.socket, events: tuple[threading.Event, ...]):
        self.connection, self.events = connection, events
        self.buffer = bytearray()

    def _wait(self, deadline: float, *, writing: bool = False) -> None:
        while True:
            timeout = min(remaining(deadline, self.events), .1)
            read, write, _ = select.select([] if writing else [self.connection],
                                           [self.connection] if writing else [], [], timeout)
            if read or write:
                return

    def send(self, value: bytes | memoryview, deadline: float) -> None:
        view = memoryview(value).cast("B")
        offset = 0
        while offset < len(view):
            self._wait(deadline, writing=True)
            try:
                count = self.connection.send(view[offset:])
            except BlockingIOError:
                continue
            if count <= 0:
                raise RuntimeError("Local Docker connection stopped accepting bytes")
            offset += count

    def read_into(self, target: memoryview, deadline: float) -> None:
        target = target.cast("B")
        offset = min(len(target), len(self.buffer))
        if offset:
            target[:offset] = self.buffer[:offset]
            del self.buffer[:offset]
        while offset < len(target):
            self._wait(deadline)
            try:
                count = self.connection.recv_into(target[offset:])
            except BlockingIOError:
                continue
            if not count:
                raise TruncatedRead(offset, len(target))
            offset += count

    def read(self, size: int, deadline: float) -> bytes:
        data = bytearray(size)
        self.read_into(memoryview(data), deadline)
        return bytes(data)

    def until(self, separator: bytes, limit: int, deadline: float) -> bytes:
        while True:
            index = self.buffer.find(separator)
            if index >= 0:
                end = index + len(separator)
                if end > limit:
                    raise RuntimeError("Docker protocol header exceeded its bound")
                value = bytes(self.buffer[:end])
                del self.buffer[:end]
                return value
            if len(self.buffer) >= limit:
                raise RuntimeError("Docker protocol header exceeded its bound")
            self._wait(deadline)
            try:
                data = self.connection.recv(min(65536, limit - len(self.buffer)))
            except BlockingIOError:
                continue
            if not data:
                raise EOFError("Local Docker connection closed during a protocol header")
            self.buffer.extend(data)


class DockerStream:
    """One exec stream with bounded framing, continuous stderr draining and deadlines."""

    def __init__(self, wire: _Wire, exec_id: str):
        self.wire, self.exec_id = wire, exec_id
        self.stderr: deque[bytes] = deque(maxlen=16)
        self._stdout_remaining = 0
        self.bytes_sent = self.bytes_received = 0

    def send(self, data: bytes | memoryview, deadline: float) -> None:
        self.wire.send(data, deadline)
        self.bytes_sent += len(data)

    def _next_stdout(self, deadline: float) -> None:
        while not self._stdout_remaining:
            try:
                header = self.wire.read(8, deadline)
            except TruncatedRead as exc:
                if not exc.received:
                    raise CleanStreamEOF("Docker exec stream closed") from exc
                raise
            stream, reserved, size = header[0], header[1:4], struct.unpack_from(">I", header, 4)[0]
            if reserved != b"\x00\x00\x00" or stream not in (1, 2, 3) or size > MAX_STREAM_CHUNK:
                raise RuntimeError("Invalid Docker stream frame")
            if stream == 1:
                self._stdout_remaining = size
            else:
                # A malicious or noisy plugin cannot grow the retained log.
                while size:
                    data = self.wire.read(min(size, 2048), deadline)
                    self.stderr.append(data)
                    size -= len(data)
                if stream == 3:
                    raise RuntimeError("Docker exec failed: " + self.diagnostics())

    def read_into(self, output: memoryview, deadline: float) -> None:
        output = output.cast("B")
        offset = 0
        while offset < len(output):
            remaining(deadline, self.wire.events)
            if self._stdout_remaining:
                count = min(len(output) - offset, self._stdout_remaining)
                self.wire.read_into(output[offset:offset + count], deadline)
                self._stdout_remaining -= count
                self.bytes_received += count
                offset += count
                continue
            self._next_stdout(deadline)

    def read(self, size: int, deadline: float) -> bytes:
        data = bytearray(size)
        self.read_into(memoryview(data), deadline)
        return bytes(data)

    def diagnostics(self) -> str:
        return b"".join(self.stderr).decode("utf-8", errors="replace")[-2000:]

    def collect(self, deadline: float, limit: int = 1024 * 1024) -> bytes:
        """Collect a bounded non-interactive command's stdout until exec closes."""
        output = bytearray()
        while True:
            try:
                self._next_stdout(deadline)
            except CleanStreamEOF:
                return bytes(output)
            count = min(self._stdout_remaining, 65536)
            if len(output) + count > limit:
                raise RuntimeError("Docker command output exceeded its bound")
            output.extend(self.read(count, deadline))

    def close(self) -> None:
        try:
            self.wire.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.wire.connection.close()


class DockerUnixClient:
    """Small fixed-scope Engine API client; never uses TCP, SSH or HTTP proxies."""

    def __init__(self, endpoint: str, events: tuple[threading.Event, ...] = ()):
        if not endpoint.startswith("unix:///") or any(character in endpoint for character in "\r\n\x00?#"):
            raise ValueError("Only a local Docker Unix socket is allowed")
        self.path, self.events = endpoint[len("unix://"):], events

    def _connect(self, deadline: float) -> _Wire:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.setblocking(False)
        wire = _Wire(connection, self.events)
        try:
            # macOS defaults to 8 KiB, which fragments multi-megabyte frames.
            # This is a bounded throughput hint; unsupported tuning must not
            # prevent access through an otherwise working local Docker socket.
            for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
                try:
                    connection.setsockopt(socket.SOL_SOCKET, option, SOCKET_BUFFER_BYTES)
                except OSError:
                    pass
            result = connection.connect_ex(self.path)
            if result not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
                raise OSError(result, os.strerror(result))
            if result:
                wire._wait(deadline, writing=True)
                result = connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if result:
                    raise OSError(result, os.strerror(result))
            return wire
        except Exception:
            connection.close()
            raise

    def _open(self, method: str, path: str, body: bytes, deadline: float, *, upgrade: bool = False,
              content_type: str = "application/json") -> tuple[_Wire, int, dict[str, str]]:
        wire = self._connect(deadline)
        try:
            extra = "Connection: Upgrade\r\nUpgrade: tcp\r\n" if upgrade else "Connection: close\r\n"
            headers = (f"{method} /{API_VERSION}{path} HTTP/1.1\r\nHost: docker\r\n"
                       f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n{extra}\r\n").encode("ascii")
            wire.send(headers, deadline)
            wire.send(body, deadline)
            raw = wire.until(b"\r\n\r\n", MAX_HTTP_HEADER, deadline).decode("iso-8859-1")
            lines = raw.split("\r\n")
            match = re.fullmatch(r"HTTP/1\.[01] ([0-9]{3})(?: .*)?", lines[0])
            if match is None:
                raise RuntimeError("Malformed Docker HTTP response")
            fields: dict[str, str] = {}
            for line in lines[1:]:
                if not line:
                    continue
                name, separator, value = line.partition(":")
                name, value = name.strip().lower(), value.strip()
                if not separator or name in fields:
                    raise RuntimeError("Ambiguous Docker HTTP response headers")
                fields[name] = value
            return wire, int(match.group(1)), fields
        except Exception:
            wire.connection.close()
            raise

    @staticmethod
    def _body(wire: _Wire, fields: dict[str, str], deadline: float, limit: int) -> bytes:
        if "transfer-encoding" in fields:
            if fields["transfer-encoding"].lower() != "chunked" or "content-length" in fields:
                raise RuntimeError("Unsupported Docker HTTP response framing")
            output = bytearray()
            while True:
                line = wire.until(b"\r\n", 128, deadline)[:-2]
                if not re.fullmatch(rb"[0-9a-fA-F]+", line):
                    raise RuntimeError("Invalid Docker HTTP chunk size")
                size = int(line, 16)
                if len(output) + size > limit:
                    raise RuntimeError("Docker response exceeded its bound")
                if not size:
                    if wire.read(2, deadline) != b"\r\n":
                        raise RuntimeError("Unexpected Docker HTTP trailers")
                    return bytes(output)
                output.extend(wire.read(size, deadline))
                if wire.read(2, deadline) != b"\r\n":
                    raise RuntimeError("Malformed Docker HTTP chunk")
        length = fields.get("content-length", "0")
        if not length.isdecimal() or int(length) > limit:
            raise RuntimeError("Docker response exceeded its bound")
        return wire.read(int(length), deadline)

    def request(self, method: str, path: str, deadline: float, *, data=None, body: bytes | None = None,
                content_type: str = "application/json", limit: int = 4 * 1024 * 1024,
                allow_status: tuple[int, ...] = ()) -> tuple[int, bytes]:
        if body is None:
            body = json.dumps(data).encode("utf-8") if data is not None else b""
        wire, status, fields = self._open(method, path, body, deadline, content_type=content_type)
        try:
            result = self._body(wire, fields, deadline, limit)
            if not 200 <= status < 300 and status not in allow_status:
                raise RuntimeError(f"Local Docker API returned {status}: {result[-2000:].decode(errors='replace')}")
            return status, result
        finally:
            wire.connection.close()

    def json(self, method: str, path: str, deadline: float, *, data=None):
        _, body = self.request(method, path, deadline, data=data)
        return json.loads(body) if body else None

    def exec(self, container: str, command: list[str], deadline: float, *, stdin: bool = True) -> DockerStream:
        created = self.json("POST", f"/containers/{quote(container, safe='')}/exec", deadline,
                            data={"AttachStdin": stdin, "AttachStdout": True, "AttachStderr": True,
                                  "Tty": False, "Cmd": command})
        identity = created.get("Id")
        if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise RuntimeError("Docker returned an invalid exec identity")
        body = b'{"Detach":false,"Tty":false}'
        wire, status, fields = self._open("POST", f"/exec/{identity}/start", body, deadline, upgrade=True)
        if status != 101 or fields.get("upgrade", "").lower() != "tcp":
            try:
                message = self._body(wire, fields, deadline, 4096)
                raise RuntimeError(f"Docker rejected the local exec stream ({status}): {message!r}")
            finally:
                wire.connection.close()
        return DockerStream(wire, identity)

    def put_files(self, container: str, files: dict[str, tuple[bytes, int]], deadline: float) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, (data, permissions) in files.items():
                if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
                    raise ValueError("Runtime archive names must be flat filenames")
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), permissions
                archive.addfile(info, io.BytesIO(data))
        self.request("PUT", f"/containers/{quote(container, safe='')}/archive?path=/work", deadline,
                     body=buffer.getvalue(), content_type="application/x-tar")

    def get_file(self, container: str, name: str, deadline: float, limit: int = 8 * 1024 * 1024) -> bytes:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
            raise ValueError("Runtime archive names must be flat filenames")
        _, payload = self.request("GET", f"/containers/{quote(container, safe='')}/archive?path=/work/{name}",
                                  deadline, limit=limit + 64 * 1024)
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
            members = archive.getmembers()
            if len(members) != 1 or members[0].name != name or not members[0].isfile() or members[0].size > limit:
                raise RuntimeError("Unexpected Docker runtime archive")
            source = archive.extractfile(members[0])
            if source is None:
                raise RuntimeError("Docker runtime archive is missing its file")
            data = source.read(limit + 1)
            if len(data) != members[0].size:
                raise RuntimeError("Truncated Docker runtime archive")
            return data
