"""An Orbbec depth camera read through its vendor SDK."""

from __future__ import annotations

import time

from pybravo.vision.sources.base import CameraSource


class OrbbecSource(CameraSource):
    """Publishes the colour image and keeps the newest depth frame alongside.

    Viewers and evidence use the colour JPEG like any other camera. Analysis
    that needs depth reads ``latest_camera_frame``.
    """

    kind = "orbbec"

    def __init__(self, camera_id: str, *, fps: float = 5.0, quality: int = 80, camera_factory=None,
                 **common) -> None:
        super().__init__(camera_id, **common)
        self._fps = float(fps)
        self._quality = int(quality)
        self._camera_factory = camera_factory
        self._latest_camera_frame = None

    def _pump(self) -> None:
        if self._camera_factory is not None:
            camera = self._camera_factory()
        else:
            from pybravo.vision.camera import FemtoBoltCamera

            camera = FemtoBoltCamera()
        camera.open()
        try:
            interval = 1.0 / self._fps if self._fps > 0 else 0.0
            while not self._stop.is_set():
                started = time.monotonic()
                frame = camera.capture()
                self._latest_camera_frame = frame
                self._publish(frame.color_jpeg(self._quality), captured_at=frame.timestamp)
                self._stop.wait(max(0.0, interval - (time.monotonic() - started)))
        finally:
            camera.close()

    def latest_camera_frame(self):
        """The newest colour-and-depth frame, or ``None`` before the first one."""
        return self._latest_camera_frame

    def _extra_status(self) -> dict:
        frame = self._latest_camera_frame
        return {"depth": frame is not None and frame.depth is not None}
