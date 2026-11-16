"""What every camera source has in common: a thread, a buffer and a status."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque

from pybravo.vision.frames import Frame, FrameRing

logger = logging.getLogger(__name__)

_FIRST_RETRY_S = 0.5
_MAX_RETRY_S = 5.0


class CameraError(Exception):
    """The camera could not do what was asked."""


class CameraSource:
    """One camera, read on its own thread into a buffer of recent frames.

    A subclass implements ``_pump``: connect, then call ``_publish`` for each
    frame until ``self._stop`` is set or the camera fails. Returning or
    raising ends that connection; the base class waits and connects again.
    Request handlers only ever read ``ring``, so a slow or dead camera cannot
    hold one up.
    """

    kind = "base"

    def __init__(self, camera_id: str, *, name: str = "", roles: tuple[str, ...] | list[str] = (),
                 ring: FrameRing | None = None) -> None:
        self.id = camera_id
        self.name = name or camera_id
        self.roles = list(roles)
        self.ring = ring or FrameRing()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._seq = 0
        self._connected = False
        self._last_error: str | None = None
        self._reconnects = 0
        self._retry_s = _FIRST_RETRY_S
        self._arrivals: deque[float] = deque(maxlen=120)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"camera-{self.id}", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        self._interrupt()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout_s)
        self._connected = False

    def _interrupt(self) -> None:
        """Unblock ``_pump`` so a stop does not wait out a read timeout."""

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._pump()
                if not self._stop.is_set():
                    self._last_error = "camera stopped sending"
            except Exception as exc:
                if not self._stop.is_set():
                    self._last_error = str(exc) or type(exc).__name__
                    logger.warning("Camera %s: %s", self.id, self._last_error)
            self._connected = False
            if self._stop.is_set():
                break
            self._reconnects += 1
            self._stop.wait(self._retry_s)
            self._retry_s = min(self._retry_s * 2, _MAX_RETRY_S)

    def _pump(self) -> None:
        raise NotImplementedError

    # -- frames ------------------------------------------------------------

    def _make_frame(self, jpeg: bytes, *, captured_at: float | None = None, camera_seq: int | None = None,
                    camera_time: float | None = None) -> Frame:
        received_at = time.time()
        with self._lock:
            self._seq += 1
            seq = self._seq
        # A capture time later than its arrival is a clock estimate gone wrong.
        if captured_at is None or captured_at > received_at:
            captured_at = received_at
        return Frame(jpeg, seq, captured_at, received_at, camera_seq, camera_time)

    def _publish(self, jpeg: bytes, **stamps) -> Frame:
        frame = self._make_frame(jpeg, **stamps)
        self.ring.append(frame)
        self._arrivals.append(frame.received_at)
        if not self._connected:
            logger.info("Camera %s is delivering frames", self.id)
        self._connected = True
        self._last_error = None
        self._retry_s = _FIRST_RETRY_S
        return frame

    # The frame size to ask ``still`` for to get the camera's largest picture of
    # the same view as its live one, for a camera that has one. None otherwise.
    largest_still: str | None = None

    def still(self, **options) -> Frame:
        """One picture on request. By default, the newest buffered frame."""
        frame = self.ring.latest()
        if frame is None:
            raise CameraError(f"Camera {self.id} has no frame yet")
        return frame

    def control(self, var: str, val: str) -> dict:
        raise CameraError(f"Camera {self.id} has no settings to change")

    # -- status ------------------------------------------------------------

    def fps(self, window_s: float = 3.0) -> float:
        now = time.time()
        recent = [stamp for stamp in list(self._arrivals) if now - stamp <= window_s]
        if len(recent) < 2:
            return 0.0
        return (len(recent) - 1) / (recent[-1] - recent[0]) if recent[-1] > recent[0] else 0.0

    def status(self) -> dict:
        latest = self.ring.latest()
        size = latest.size if latest else None
        result = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "roles": list(self.roles),
            "connected": self._connected,
            "fps": round(self.fps(), 1),
            "frames": self._seq,
            "width": size[0] if size else None,
            "height": size[1] if size else None,
            "last_frame_age_s": round(time.time() - latest.received_at, 2) if latest else None,
            "last_error": self._last_error,
            "reconnects": self._reconnects,
            "buffer_frames": len(self.ring),
            "buffer_bytes": self.ring.total_bytes,
        }
        result.update(self._extra_status())
        return result

    def _extra_status(self) -> dict:
        return {}
