"""A network camera that exists only in tests.

It speaks the contract in ``docs/camera-firmware.md`` on the loopback
interface: a web port (``/info``, ``/capture``, ``/control``), a stream port
(``/stream``), and a UDP discovery responder. ``api=1`` behaves like a camera
that offers only the stream and single captures.

Frames are one tiny synthetic JPEG with a comment segment carrying the frame
number, so every frame is a valid, distinct image and no lab picture is needed.
"""

from __future__ import annotations

import base64
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from pybravo.vision.discovery import DISCOVERY_PROBE, SERVICE_NAME
from pybravo.vision.mjpeg import format_part
from pybravo.vision.udp_stream import SUBSCRIBE_PROBE, UNSUBSCRIBE_PROBE, build_fragments

BOUNDARY = b"123456789000000000000987654321"

# 32x24 synthetic gradient, generated once and embedded so the fake needs no
# image library.
_TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABQODxIPDRQSEBIXFRQYHjIhHhwcHj0sLiQySUBMS0dARkVQWnNiUFVtVkVGZIhlbXd7gYKBTmCN"
    "l4x9lnN+gXz/2wBDARUXFx4aHjshITt8U0ZTfHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHz/wAAR"
    "CAAYACADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEG"
    "E1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWG"
    "h4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEB"
    "AQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYk"
    "NOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0"
    "tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDnBDThDV4Q10fhJNn2v32f+zVcKpwwnzy5"
    "TkBDThDXX+K03/ZPbf8A+y1z4hrvpVboipPkk4loQ04Q+1FFeFTkzzXJjhDThDRRXoU5MlyZ/9k="
)

FRAME_WIDTH = 32
FRAME_HEIGHT = 24


def frame_jpeg(seq: int) -> bytes:
    """The fake's frame number ``seq``: the base image plus a comment naming it."""
    comment = f"seq={seq}".encode("ascii")
    return _TINY_JPEG[:2] + b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment + _TINY_JPEG[2:]


def frame_seq(jpeg: bytes) -> int | None:
    """The frame number a fake frame carries in its comment segment."""
    if jpeg[2:4] != b"\xff\xfe":
        return None
    (length,) = struct.unpack(">H", jpeg[4:6])
    text = jpeg[6:4 + length].decode("ascii", errors="replace")
    return int(text.split("=", 1)[1]) if text.startswith("seq=") else None


class FakeCameraDevice:
    """Start with ``with FakeCameraDevice() as camera:`` and read its URLs.

    Faults:
      * ``stall_after`` — stop sending after that many stream frames but keep
        the connection open, like a camera that has hung.
      * ``drop_after`` — close the stream abruptly after that many frames.
      * ``omit_content_length`` — leave ``Content-Length`` out of stream parts.
      * ``single_viewer`` — a second stream reader waits until the first is
        gone, as the real device's single stream task does.
      * ``udp_drop_every`` — leave out one datagram of every Nth UDP frame, so
        that frame can never be completed.
    """

    def __init__(
        self,
        api: int = 2,
        *,
        fps: float = 100.0,
        camera_id: str = "a1b2c3d4e5f6",
        token: str = "",
        single_viewer: bool = True,
        omit_content_length: bool = False,
        stall_after: int | None = None,
        drop_after: int | None = None,
        capture_delay_s: float = 0.0,
        udp_payload_bytes: int = 200,
        udp_drop_every: int | None = None,
    ) -> None:
        self.api = api
        self.fps = fps
        self.camera_id = camera_id
        self.token = token
        self.single_viewer = single_viewer
        self.omit_content_length = omit_content_length
        self.stall_after = stall_after
        self.drop_after = drop_after
        self.capture_delay_s = capture_delay_s
        self.udp_payload_bytes = udp_payload_bytes
        self.udp_drop_every = udp_drop_every
        self.udp_frames_sent = 0
        self._subscriber: tuple[str, int] | None = None
        self._subscriber_seen = 0.0
        self._subscriber_interval = 0.0

        self.settings: dict[str, int | str] = {"framesize": "svga", "quality": 12}
        self.frames_sent = 0
        self.stream_connections = 0
        self.kicks = 0
        self.control_calls: list[tuple[str, str]] = []
        self.discovery_probes = 0

        self._seq = 0
        self._started_at = time.monotonic()
        self._lock = threading.Lock()
        self._stream_slot = threading.Lock()
        self._kick = threading.Event()
        self._stop = threading.Event()
        self._streaming = False
        self._threads: list[threading.Thread] = []

        self._web = ThreadingHTTPServer(("127.0.0.1", 0), self._web_handler())
        self._stream = ThreadingHTTPServer(("127.0.0.1", 0), self._stream_handler())
        self._web.daemon_threads = True
        self._stream.daemon_threads = True
        self._udp: socket.socket | None = None
        if api >= 2:
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.bind(("127.0.0.1", 0))
            self._udp.settimeout(0.05)

    # -- addresses ---------------------------------------------------------

    @property
    def http_port(self) -> int:
        return self._web.server_address[1]

    @property
    def stream_port(self) -> int:
        return self._stream.server_address[1]

    @property
    def udp_port(self) -> int:
        assert self._udp is not None, "a version 1 camera has no discovery responder"
        return self._udp.getsockname()[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.http_port}"

    @property
    def stream_url(self) -> str:
        return f"http://127.0.0.1:{self.stream_port}/stream"

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> FakeCameraDevice:
        for target in (self._web.serve_forever, self._stream.serve_forever):
            thread = threading.Thread(target=target, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self._threads.append(thread)
        if self._udp is not None:
            for target in (self._serve_discovery, self._serve_udp_video):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                self._threads.append(thread)
        return self

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        self._web.shutdown()
        self._stream.shutdown()
        self._web.server_close()
        self._stream.server_close()
        for thread in self._threads:
            thread.join(timeout=2)
        if self._udp is not None:
            self._udp.close()

    def __enter__(self) -> FakeCameraDevice:
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.stop()

    # -- behaviour ---------------------------------------------------------

    def device_time(self) -> float:
        """The camera's own clock: seconds since it started."""
        return time.monotonic() - self._started_at

    def info(self) -> dict:
        return {
            "service": SERVICE_NAME,
            "api": 2,
            "id": self.camera_id,
            "name": f"xiaocam-{self.camera_id[-6:]}",
            "firmware": "2.0.0-fake",
            "model": "fake-camera",
            "sensor": "FAKE",
            "ip": "127.0.0.1",
            "http_port": self.http_port,
            "stream_port": self.stream_port,
            "stream_path": "/stream",
            "capture_path": "/capture",
            "width": FRAME_WIDTH,
            "height": FRAME_HEIGHT,
            "quality": self.settings["quality"],
            "fps": round(self.fps, 1) if self._streaming else 0,
            "streaming": self._streaming,
            "rssi": -40,
            "uptime_s": int(self.device_time()),
            "free_heap": 200000,
            "free_psram": 3000000,
            "udp_stream": True,
            "udp_streaming": self._subscriber is not None,
            "time": round(self.device_time(), 6),
        }

    def _next_frame(self) -> tuple[int, bytes]:
        with self._lock:
            self._seq += 1
            return self._seq, frame_jpeg(self._seq)

    def _serve_discovery(self) -> None:
        assert self._udp is not None
        while not self._stop.is_set():
            try:
                payload, sender = self._udp.recvfrom(256)
            except (TimeoutError, OSError):
                continue
            if payload.startswith(SUBSCRIBE_PROBE):
                text = payload.decode("ascii", errors="replace")
                fps = float(text.split("fps=", 1)[1].split()[0]) if "fps=" in text else self.fps
                self._subscriber_interval = 1.0 / fps
                self._subscriber_seen = time.monotonic()
                self._subscriber = sender
            elif payload.startswith(UNSUBSCRIBE_PROBE):
                self._subscriber = None
            elif payload.startswith(DISCOVERY_PROBE):
                self.discovery_probes += 1
                self._udp.sendto(json.dumps(self.info()).encode("utf-8"), sender)

    def _serve_udp_video(self) -> None:
        """Send frames to the subscriber until the subscription lapses."""
        assert self._udp is not None
        while not self._stop.is_set():
            subscriber = self._subscriber
            if subscriber is None or time.monotonic() - self._subscriber_seen > 3.0:
                time.sleep(0.005)
                continue
            seq, jpeg = self._next_frame()
            datagrams = build_fragments(jpeg, seq, int(self.device_time() * 1_000_000), self.udp_payload_bytes)
            self.udp_frames_sent += 1
            if self.udp_drop_every and self.udp_frames_sent % self.udp_drop_every == 0:
                datagrams = datagrams[:-1]
            try:
                for datagram in datagrams:
                    self._udp.sendto(datagram, subscriber)
            except OSError:
                pass
            time.sleep(self._subscriber_interval)

    def _web_handler(self) -> type[BaseHTTPRequestHandler]:
        device = self

        class WebHandler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def _send(self, status: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                if url.path == "/":
                    self._send(200, b"<html>fake camera</html>", "text/html")
                elif url.path == "/capture":
                    if device.capture_delay_s:
                        time.sleep(device.capture_delay_s)
                    seq, jpeg = device._next_frame()
                    extra = {}
                    if device.api >= 2:
                        extra = {"X-Timestamp": f"{device.device_time():.6f}", "X-Seq": str(seq)}
                    self._send(200, jpeg, "image/jpeg", extra)
                elif url.path == "/info" and device.api >= 2:
                    self._send(200, json.dumps(device.info()).encode("utf-8"), "application/json")
                elif url.path == "/control" and device.api >= 2:
                    if device.token and self.headers.get("X-Camera-Token") != device.token:
                        self._send(403, b'{"error":"token required"}', "application/json")
                        return
                    var = (query.get("var") or [""])[0]
                    val = (query.get("val") or [""])[0]
                    device.control_calls.append((var, val))
                    if var == "kick_stream":
                        device.kicks += 1
                        device._kick.set()
                    elif var:
                        device.settings[var] = int(val) if val.lstrip("-").isdigit() else val
                    self._send(200, json.dumps(device.info()).encode("utf-8"), "application/json")
                else:
                    self._send(404, b"not found", "text/plain")

        return WebHandler

    def _stream_handler(self) -> type[BaseHTTPRequestHandler]:
        device = self

        class StreamHandler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                if urlsplit(self.path).path != "/stream":
                    self.send_error(404)
                    return
                query = parse_qs(urlsplit(self.path).query)
                fps = float((query.get("fps") or [device.fps])[0])
                if device.single_viewer:
                    # The real device has one stream task: a second reader gets
                    # no answer until the first is gone.
                    while not device._stream_slot.acquire(timeout=0.02):
                        if device._stop.is_set():
                            return
                try:
                    self._stream(fps)
                finally:
                    if device.single_viewer:
                        device._stream_slot.release()

            def _stream(self, fps: float) -> None:
                device.stream_connections += 1
                device._kick.clear()
                device._streaming = True
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=" + BOUNDARY.decode())
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                sent = 0
                try:
                    while not device._stop.is_set() and not device._kick.is_set():
                        if device.stall_after is not None and sent >= device.stall_after:
                            time.sleep(0.02)
                            continue
                        if device.drop_after is not None and sent >= device.drop_after:
                            self.connection.shutdown(socket.SHUT_RDWR)
                            return
                        seq, jpeg = device._next_frame()
                        headers = {}
                        if device.api >= 2:
                            headers = {"X-Timestamp": f"{device.device_time():.6f}", "X-Seq": str(seq)}
                        part = format_part(jpeg, BOUNDARY, headers)
                        if device.omit_content_length:
                            part = part.replace(b"Content-Length: %d\r\n" % len(jpeg), b"", 1)
                        self.wfile.write(part)
                        self.wfile.flush()
                        sent += 1
                        device.frames_sent += 1
                        time.sleep(1.0 / fps)
                except OSError:
                    pass
                finally:
                    device._streaming = False

        return StreamHandler
