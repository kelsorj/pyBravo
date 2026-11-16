"""A network camera that speaks the interface in docs/camera-firmware.md."""

from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from pybravo.vision.discovery import DISCOVERY_PORT, probe_camera
from pybravo.vision.frames import Frame
from pybravo.vision.mjpeg import MjpegReader, boundary_from_content_type
from pybravo.vision.sources.base import CameraError, CameraSource
from pybravo.vision.udp_stream import UdpFrameReceiver

logger = logging.getLogger(__name__)


class MjpegHttpSource(CameraSource):
    """Reads the camera's stream and keeps the single stream slot.

    Works with a version 1 camera (stream and captures only). With version 2
    it also lines the camera's clock up with the host's, reclaims the stream
    from a dead reader, and can read UDP video instead of the HTTP stream.
    """

    kind = "mjpeg_http"
    # The sensor's full size. Smaller sizes are the same view scaled down.
    largest_still = "uxga"

    def __init__(self, camera_id: str, url: str, *, transport: str = "http", stream_url: str | None = None,
                 fps: int | None = None, timeout_s: float = 5.0, udp_port: int = DISCOVERY_PORT, **common) -> None:
        super().__init__(camera_id, **common)
        self._url = url.rstrip("/")
        self._transport = transport
        self._stream_url = stream_url
        self._fps = fps
        self._timeout_s = timeout_s
        self._udp_port = udp_port
        self._info: dict = {}
        self._clock_offset: float | None = None
        self._response = None

    # -- requests ----------------------------------------------------------

    def _get(self, url: str, timeout_s: float | None = None):
        return urllib.request.urlopen(url, timeout=timeout_s or self._timeout_s)

    def _measure_clock_offset(self) -> float | None:
        """Host time minus camera time, from the quickest of a few round trips."""
        best: tuple[float, float] | None = None
        for _ in range(3):
            try:
                asked = time.time()
                with self._get(self._info["base_url"] + "/info") as response:
                    info = json.loads(response.read())
                answered = time.time()
            except (OSError, ValueError):
                continue
            camera_time = info.get("time")
            if not isinstance(camera_time, (int, float)):
                continue
            round_trip = answered - asked
            if best is None or round_trip < best[0]:
                best = (round_trip, (asked + answered) / 2 - camera_time)
        return best[1] if best else None

    def _stamps(self, camera_seq: int | None, camera_time: float | None) -> dict:
        captured_at = None
        if camera_time is not None and self._clock_offset is not None:
            captured_at = camera_time + self._clock_offset
        return {"captured_at": captured_at, "camera_seq": camera_seq, "camera_time": camera_time}

    # -- reading -----------------------------------------------------------

    def _pump(self) -> None:
        self._info = probe_camera(self._url, self._timeout_s)
        version_two = int(self._info.get("api") or 1) >= 2
        self._clock_offset = self._measure_clock_offset() if version_two else None
        if self._transport == "udp" and self._info.get("udp_stream"):
            self._pump_udp()
        else:
            self._pump_http(version_two)

    def _pump_http(self, version_two: bool) -> None:
        stream_url = self._stream_url or self._info["stream_url"]
        if self._fps:
            stream_url += ("&" if "?" in stream_url else "?") + f"fps={int(self._fps)}"
        try:
            response = self._get(stream_url)
        except OSError:
            if version_two:
                # The camera has one stream slot. No answer usually means a
                # reader that went away is still holding it.
                self._kick()
            raise
        self._response = response
        try:
            reader = MjpegReader(response, boundary_from_content_type(response.headers.get("Content-Type")))
            while not self._stop.is_set():
                part = reader.read_part()
                if part is None:
                    raise CameraError("the camera closed the stream")
                self._publish(part.jpeg, **self._stamps(part.seq, part.timestamp))
        finally:
            self._response = None
            response.close()

    def _pump_udp(self) -> None:
        host = urllib.parse.urlsplit(self._info["base_url"]).hostname or ""
        with UdpFrameReceiver(host, self._udp_port, fps=self._fps, timeout_s=self._timeout_s) as receiver:
            while not self._stop.is_set():
                frame = receiver.read_frame()
                if frame is None:
                    raise CameraError("no UDP video arrived")
                self._publish(frame.jpeg, **self._stamps(frame.seq, frame.timestamp))

    def _kick(self) -> None:
        try:
            with self._get(self._info["base_url"] + "/control?var=kick_stream&val=1", 3.0):
                logger.info("Camera %s: reclaimed the stream from another reader", self.id)
        except OSError as exc:
            logger.debug("Camera %s: could not reclaim the stream: %s", self.id, exc)

    def _interrupt(self) -> None:
        """Wake the thread reading the stream, without waiting for it.

        Shutting the socket down makes the read in progress return at once.
        Closing the response from here would not do: it waits for that read,
        which is as long as the camera takes to send, or to time out.
        """
        response = self._response
        if response is None:
            return
        connection = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        try:
            if connection is not None:
                connection.shutdown(socket.SHUT_RDWR)
            else:
                response.close()
        except OSError:
            pass

    # -- on request --------------------------------------------------------

    def still(self, framesize: str | None = None, settle: int | None = None, **_ignored) -> Frame:
        """One picture taken now, optionally at a larger size than the stream."""
        if not self._info:
            self._info = probe_camera(self._url, self._timeout_s)
        query = {}
        if framesize:
            query["framesize"] = framesize
        if settle is not None:
            query["settle"] = str(settle)
        url = self._info["capture_url"] + ("?" + urllib.parse.urlencode(query) if query else "")
        try:
            with self._get(url, max(self._timeout_s, 15.0)) as response:
                jpeg = response.read()
                seq = response.headers.get("X-Seq")
                stamp = response.headers.get("X-Timestamp")
        except OSError as exc:
            raise CameraError(f"Camera {self.id} did not return a picture: {exc}") from exc
        return self._make_frame(
            jpeg,
            **self._stamps(int(seq) if seq and seq.isdigit() else None, float(stamp) if stamp else None),
        )

    def control(self, var: str, val: str) -> dict:
        if int(self._info.get("api") or 1) < 2:
            raise CameraError(f"Camera {self.id} has no settings to change")
        url = self._info["base_url"] + "/control?" + urllib.parse.urlencode({"var": var, "val": val})
        try:
            with self._get(url) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise CameraError(f"Camera {self.id} refused {var}={val}") from exc
        except (OSError, ValueError) as exc:
            raise CameraError(f"Camera {self.id} did not answer: {exc}") from exc

    def _extra_status(self) -> dict:
        return {
            "url": self._url,
            "transport": "udp" if self._transport == "udp" and self._info.get("udp_stream") else "http",
            "api": self._info.get("api"),
            "camera_name": self._info.get("name"),
            "firmware": self._info.get("firmware"),
            "clock_offset_known": self._clock_offset is not None,
        }
