"""A camera frame and a bounded buffer of recent frames.

Frames stay as the JPEG bytes the camera produced. Nothing here decodes an
image, so viewers, recorders and analysis all read the same buffer without
each one re-encoding.
"""

from __future__ import annotations

import struct
import threading
import time
from collections import deque
from dataclasses import dataclass

from pybravo.vision.mjpeg import jpeg_size

# One frame as one WebSocket message: capture time and frame number, then
# the JPEG. The same layout travels from the hub to the server to the page.
_MESSAGE_HEADER = struct.Struct(">dI")


@dataclass(frozen=True)
class Frame:
    """One picture from one camera.

    ``captured_at`` and ``received_at`` are host wall-clock seconds
    (``time.time()``), the same clock the server stamps robot events with.
    ``captured_at`` is the best estimate of when the picture was exposed;
    ``received_at`` is when the hub got it. ``seq`` counts frames the hub has
    taken from this camera; ``camera_seq`` and ``camera_time`` are the
    camera's own counter and clock, when it reports them.
    """

    jpeg: bytes
    seq: int
    captured_at: float
    received_at: float
    camera_seq: int | None = None
    camera_time: float | None = None

    @property
    def size(self) -> tuple[int, int] | None:
        """Width and height read from the JPEG header."""
        return jpeg_size(self.jpeg)

    def meta(self) -> dict:
        size = self.size
        return {
            "seq": self.seq,
            "captured_at": self.captured_at,
            "received_at": self.received_at,
            "camera_seq": self.camera_seq,
            "camera_time": self.camera_time,
            "bytes": len(self.jpeg),
            "width": size[0] if size else None,
            "height": size[1] if size else None,
        }


class FrameRing:
    """The most recent frames from one camera, bounded by bytes and age.

    Writers call ``append`` from the camera's own thread. Readers never block
    a writer for longer than a list copy.
    """

    def __init__(self, max_bytes: int = 48 * 1024 * 1024, max_age_s: float = 30.0) -> None:
        self._max_bytes = max_bytes
        self._max_age_s = max_age_s
        self._frames: deque[Frame] = deque()
        self._bytes = 0
        self._condition = threading.Condition()

    def append(self, frame: Frame) -> None:
        with self._condition:
            self._frames.append(frame)
            self._bytes += len(frame.jpeg)
            horizon = frame.received_at - self._max_age_s
            while len(self._frames) > 1 and (
                self._bytes > self._max_bytes or self._frames[0].received_at < horizon
            ):
                self._bytes -= len(self._frames.popleft().jpeg)
            self._condition.notify_all()

    def __len__(self) -> int:
        with self._condition:
            return len(self._frames)

    @property
    def total_bytes(self) -> int:
        with self._condition:
            return self._bytes

    def latest(self) -> Frame | None:
        with self._condition:
            return self._frames[-1] if self._frames else None

    def wait_newer(self, after_seq: int | None, timeout_s: float) -> Frame | None:
        """The newest frame once one newer than ``after_seq`` exists.

        Returns ``None`` if none arrives within ``timeout_s``. A reader that
        falls behind gets the newest frame, not every frame it missed.
        """
        deadline = time.monotonic() + timeout_s
        with self._condition:
            while True:
                if self._frames and (after_seq is None or self._frames[-1].seq > after_seq):
                    return self._frames[-1]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)

    def nearest(self, at: float) -> Frame | None:
        """The frame whose capture time is closest to ``at``."""
        with self._condition:
            if not self._frames:
                return None
            return min(self._frames, key=lambda frame: abs(frame.captured_at - at))

    def first_after(self, at: float) -> Frame | None:
        """The earliest frame captured at or after ``at``."""
        with self._condition:
            for frame in self._frames:
                if frame.captured_at >= at:
                    return frame
            return None

    def window(self, start: float, end: float) -> list[Frame]:
        """Every frame captured between ``start`` and ``end``, oldest first."""
        with self._condition:
            return [frame for frame in self._frames if start <= frame.captured_at <= end]


def pack_frame_message(frame: Frame) -> bytes:
    """A frame as one binary message: 8-byte capture time, 4-byte number, JPEG."""
    return _MESSAGE_HEADER.pack(frame.captured_at, frame.seq & 0xFFFFFFFF) + frame.jpeg


def unpack_frame_message(message: bytes) -> tuple[float, int, bytes]:
    """Capture time, frame number and JPEG from one binary message."""
    if len(message) < _MESSAGE_HEADER.size:
        raise ValueError("Frame message is too short")
    captured_at, seq = _MESSAGE_HEADER.unpack_from(message)
    return captured_at, seq, message[_MESSAGE_HEADER.size:]
