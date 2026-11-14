"""The stream parser, the discovery probe and the fake camera they are tested against."""

import io
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from pybravo.vision.discovery import (
    DISCOVERY_PROBE,
    camera_urls,
    discover_cameras,
    parse_discovery_reply,
    probe_camera,
)
from pybravo.vision.mjpeg import (
    MjpegError,
    MjpegReader,
    boundary_from_content_type,
    format_part,
    jpeg_size,
)
from tests.fakes.fake_camera_device import (
    BOUNDARY,
    FRAME_HEIGHT,
    FRAME_WIDTH,
    FakeCameraDevice,
    frame_jpeg,
    frame_seq,
)


def _read_stream(url: str, count: int, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        reader = MjpegReader(response, boundary_from_content_type(response.headers.get("Content-Type")))
        parts = []
        for part in reader:
            parts.append(part)
            if len(parts) == count:
                break
        return parts


# -- stream parser ---------------------------------------------------------


def test_boundary_is_read_from_content_type_with_or_without_leading_dashes():
    assert boundary_from_content_type("multipart/x-mixed-replace;boundary=abc123") == b"abc123"
    assert boundary_from_content_type('multipart/x-mixed-replace; boundary="--abc123"') == b"abc123"
    assert boundary_from_content_type("image/jpeg") is None
    assert boundary_from_content_type(None) is None


def test_jpeg_size_reads_the_frame_header_without_decoding():
    assert jpeg_size(frame_jpeg(7)) == (FRAME_WIDTH, FRAME_HEIGHT)
    assert jpeg_size(b"not a jpeg") is None


def test_reader_splits_parts_and_exposes_sequence_and_timestamp():
    stream = b"".join(
        format_part(frame_jpeg(n), BOUNDARY, {"X-Timestamp": f"{n}.500000", "X-Seq": str(n)}) for n in (1, 2, 3)
    )
    # A tiny chunk size forces every marker and header to straddle reads.
    parts = list(MjpegReader(io.BytesIO(stream), BOUNDARY, chunk_size=7))

    assert [frame_seq(part.jpeg) for part in parts] == [1, 2, 3]
    assert [part.seq for part in parts] == [1, 2, 3]
    assert parts[1].timestamp == 2.5
    assert all(jpeg_size(part.jpeg) == (FRAME_WIDTH, FRAME_HEIGHT) for part in parts)


def test_reader_handles_parts_without_a_content_length():
    def bare(n):
        jpeg = frame_jpeg(n)
        return format_part(jpeg, BOUNDARY).replace(b"Content-Length: %d\r\n" % len(jpeg), b"", 1)

    stream = bare(1) + bare(2) + b"\r\n--" + BOUNDARY
    parts = list(MjpegReader(io.BytesIO(stream), BOUNDARY, chunk_size=11))

    assert [frame_seq(part.jpeg) for part in parts] == [1, 2]
    assert parts[0].seq is None and parts[0].timestamp is None


def test_reader_without_a_boundary_falls_back_to_jpeg_markers():
    stream = b"junk" + frame_jpeg(4) + b"\r\nmore junk\r\n" + frame_jpeg(5)
    parts = list(MjpegReader(io.BytesIO(stream), None, chunk_size=13))
    assert [frame_seq(part.jpeg) for part in parts] == [4, 5]


def test_reader_stops_cleanly_on_a_truncated_frame_and_rejects_an_oversized_one():
    whole = format_part(frame_jpeg(1), BOUNDARY)
    assert list(MjpegReader(io.BytesIO(whole[:-10]), BOUNDARY)) == []

    huge = b"\r\n--" + BOUNDARY + b"\r\nContent-Length: 999999999\r\n\r\n" + b"x" * 64
    with pytest.raises(MjpegError):
        list(MjpegReader(io.BytesIO(huge), BOUNDARY, max_frame_bytes=1024))


# -- fake camera -----------------------------------------------------------


def test_version_two_camera_serves_info_capture_and_a_stamped_stream():
    with FakeCameraDevice() as camera:
        with urllib.request.urlopen(camera.base_url + "/info", timeout=3) as response:
            info = json.loads(response.read())
        assert info["service"] == "pybravo-camera" and info["api"] == 2
        assert info["stream_port"] == camera.stream_port

        with urllib.request.urlopen(camera.base_url + "/capture", timeout=3) as response:
            assert jpeg_size(response.read()) == (FRAME_WIDTH, FRAME_HEIGHT)
            assert response.headers["X-Seq"] and response.headers["X-Timestamp"]

        parts = _read_stream(camera.stream_url, 5)
        seqs = [part.seq for part in parts]
        assert seqs == sorted(seqs) and len(set(seqs)) == 5
        assert all(part.timestamp is not None for part in parts)


def test_version_one_camera_has_no_info_control_or_frame_stamps():
    with FakeCameraDevice(api=1) as camera:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(camera.base_url + "/info", timeout=3)
        assert error.value.code == 404

        parts = _read_stream(camera.stream_url, 3)
        assert all(part.seq is None and part.timestamp is None for part in parts)
        assert [jpeg_size(part.jpeg) for part in parts] == [(FRAME_WIDTH, FRAME_HEIGHT)] * 3


def test_stream_without_content_length_is_still_readable():
    with FakeCameraDevice(omit_content_length=True) as camera:
        parts = _read_stream(camera.stream_url, 4)
    assert len({frame_seq(part.jpeg) for part in parts}) == 4


def test_dropped_stream_ends_the_reader_and_a_stalled_one_times_out():
    with FakeCameraDevice(drop_after=3) as camera:
        assert len(_read_stream(camera.stream_url, 50)) == 3

    with FakeCameraDevice(stall_after=2) as camera:
        with pytest.raises(TimeoutError):
            _read_stream(camera.stream_url, 50, timeout=0.3)


def test_second_reader_waits_until_the_first_is_kicked():
    with FakeCameraDevice(fps=200) as camera:
        first = urllib.request.urlopen(camera.stream_url, timeout=3)
        reader = MjpegReader(first, BOUNDARY)
        assert reader.read_part() is not None

        got: list = []
        second = threading.Thread(target=lambda: got.extend(_read_stream(camera.stream_url, 2)), daemon=True)
        second.start()
        time.sleep(0.15)
        assert got == []  # still waiting behind the first reader

        with urllib.request.urlopen(camera.base_url + "/control?var=kick_stream&val=1", timeout=3) as response:
            assert response.status == 200
        second.join(timeout=3)
        first.close()

        assert len(got) == 2
        assert camera.kicks == 1 and camera.stream_connections == 2


def test_control_changes_a_setting_and_enforces_the_token():
    with FakeCameraDevice(token="s3cret") as camera:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(camera.base_url + "/control?var=quality&val=20", timeout=3)
        assert error.value.code == 403

        request = urllib.request.Request(
            camera.base_url + "/control?var=quality&val=20", headers={"X-Camera-Token": "s3cret"}
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            assert json.loads(response.read())["quality"] == 20
        assert camera.control_calls == [("quality", "20")]


# -- discovery -------------------------------------------------------------


def test_discovery_reply_must_be_a_pybravo_camera_and_the_sender_address_wins():
    good = json.dumps({"service": "pybravo-camera", "id": "aa11", "ip": "10.9.9.9", "stream_port": 8181}).encode()
    record = parse_discovery_reply(good, "192.168.0.50")
    assert record["ip"] == "192.168.0.50"
    assert record["stream_url"] == "http://192.168.0.50:8181/stream"
    assert record["capture_url"] == "http://192.168.0.50/capture"

    assert parse_discovery_reply(b"not json", "192.168.0.50") is None
    assert parse_discovery_reply(json.dumps({"service": "printer", "id": "x"}).encode(), "192.168.0.50") is None
    assert parse_discovery_reply(json.dumps({"service": "pybravo-camera"}).encode(), "192.168.0.50") is None
    assert parse_discovery_reply(json.dumps(["pybravo-camera"]).encode(), "192.168.0.50") is None


def test_camera_urls_use_the_reported_ports_and_paths():
    urls = camera_urls({"http_port": 8080, "stream_port": 8081, "stream_path": "/v", "capture_path": "/c"}, "cam")
    assert urls == {
        "base_url": "http://cam:8080",
        "stream_url": "http://cam:8081/v",
        "capture_url": "http://cam:8080/c",
    }


def test_discover_finds_each_camera_once_by_directed_probe():
    with FakeCameraDevice(camera_id="aaaaaaaaaaaa") as one, FakeCameraDevice(camera_id="bbbbbbbbbbbb") as two:
        found = discover_cameras(
            0.5,
            adapters=[],
            targets=[("127.0.0.1", one.udp_port), ("127.0.0.1", two.udp_port), ("127.0.0.1", one.udp_port)],
        )
        assert [camera["id"] for camera in found] == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
        assert found[0]["stream_url"] == one.stream_url
        assert found[0]["base_url"] == one.base_url
        assert one.discovery_probes == 2  # asked twice, reported once


def test_discover_returns_nothing_quickly_when_nobody_answers():
    started = time.monotonic()
    assert discover_cameras(0.2, adapters=[], targets=[("127.0.0.1", 9)]) == []
    assert time.monotonic() - started < 1.5


def test_discover_ignores_datagrams_that_are_not_cameras():
    import socket

    responder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    responder.bind(("127.0.0.1", 0))
    responder.settimeout(1)

    def answer():
        payload, sender = responder.recvfrom(256)
        assert payload == DISCOVERY_PROBE
        responder.sendto(b'{"service": "something-else", "id": "zz"}', sender)

    worker = threading.Thread(target=answer, daemon=True)
    worker.start()
    try:
        assert discover_cameras(0.3, adapters=[], targets=[("127.0.0.1", responder.getsockname()[1])]) == []
    finally:
        worker.join(timeout=2)
        responder.close()


def test_probe_reports_version_two_from_info_and_version_one_from_a_404():
    with FakeCameraDevice() as camera:
        record = probe_camera(camera.base_url)
        assert record["api"] == 2 and record["id"] == camera.camera_id
        assert record["base_url"] == camera.base_url
        assert record["stream_url"] == camera.stream_url
        assert record["capture_url"] == camera.base_url + "/capture"

    with FakeCameraDevice(api=1) as camera:
        record = probe_camera(camera.base_url)
        assert record["api"] == 1
        assert record["base_url"] == camera.base_url
        assert record["stream_url"] == "http://127.0.0.1:81/stream"
        assert record["capture_url"] == camera.base_url + "/capture"


def test_probe_raises_when_nothing_is_listening():
    with pytest.raises(OSError):
        probe_camera("http://127.0.0.1:9", timeout_s=0.5)
