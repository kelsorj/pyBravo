"""A camera attached by USB that the operating system exposes as a video device."""

from __future__ import annotations

import sys
import time

from pybravo.vision.sources.base import CameraError, CameraSource


class UvcSource(CameraSource):
    """Reads a USB video device through OpenCV and encodes each frame as JPEG.

    The first use on macOS asks for camera permission for the program that
    started the vision service; until it is granted the device will not open.
    """

    kind = "uvc"

    def __init__(self, camera_id: str, device: int = 0, *, width: int | None = None, height: int | None = None,
                 fps: float = 10.0, quality: int = 85, **common) -> None:
        super().__init__(camera_id, **common)
        self._device = int(device)
        self._width = width
        self._height = height
        self._fps = float(fps)
        self._quality = int(quality)

    def _pump(self) -> None:
        import cv2

        backend = cv2.CAP_AVFOUNDATION if sys.platform == "darwin" else cv2.CAP_ANY
        capture = cv2.VideoCapture(self._device, backend)
        try:
            if not capture.isOpened():
                raise CameraError(f"USB video device {self._device} could not be opened")
            if self._width:
                capture.set(cv2.CAP_PROP_FRAME_WIDTH, self._width)
            if self._height:
                capture.set(cv2.CAP_PROP_FRAME_HEIGHT, self._height)
            interval = 1.0 / self._fps if self._fps > 0 else 0.0
            while not self._stop.is_set():
                started = time.monotonic()
                ok, image = capture.read()
                if not ok or image is None:
                    raise CameraError(f"USB video device {self._device} stopped delivering frames")
                encoded, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, self._quality])
                if not encoded:
                    raise CameraError("JPEG encoding failed")
                self._publish(buffer.tobytes())
                self._stop.wait(max(0.0, interval - (time.monotonic() - started)))
        finally:
            capture.release()

    def _extra_status(self) -> dict:
        return {"device": self._device}
