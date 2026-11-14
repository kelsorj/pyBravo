"""Cameras with no hardware behind them: a still image, a folder of frames, a test pattern."""

from __future__ import annotations

import time
from pathlib import Path

from pybravo.vision.sources.base import CameraError, CameraSource


class StaticSource(CameraSource):
    """Publishes one image file over and over."""

    kind = "static"

    def __init__(self, camera_id: str, path: str, *, fps: float = 2.0, **common) -> None:
        super().__init__(camera_id, **common)
        self._path = Path(path)
        self._fps = float(fps)

    def _pump(self) -> None:
        import cv2

        image = cv2.imread(str(self._path))
        if image is None:
            raise CameraError(f"Could not read the image {self._path}")
        encoded, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not encoded:
            raise CameraError("JPEG encoding failed")
        jpeg = buffer.tobytes()
        while not self._stop.is_set():
            self._publish(jpeg)
            self._stop.wait(1.0 / self._fps)

    def _extra_status(self) -> dict:
        return {"path": str(self._path)}


class ReplaySource(CameraSource):
    """Plays the JPEG files in a folder in name order, as if they were live."""

    kind = "replay"

    def __init__(self, camera_id: str, path: str, *, fps: float = 5.0, loop: bool = True, **common) -> None:
        super().__init__(camera_id, **common)
        self._path = Path(path)
        self._fps = float(fps)
        self._loop = loop

    def _pump(self) -> None:
        files = sorted(p for p in self._path.iterdir() if p.suffix.lower() in (".jpg", ".jpeg"))
        if not files:
            raise CameraError(f"No JPEG files in {self._path}")
        while not self._stop.is_set():
            for file in files:
                if self._stop.is_set():
                    return
                self._publish(file.read_bytes())
                self._stop.wait(1.0 / self._fps)
            if not self._loop:
                # Hold the last frame without reconnecting.
                self._stop.wait()

    def _extra_status(self) -> dict:
        return {"path": str(self._path)}


class SyntheticSource(CameraSource):
    """A moving test pattern with the frame number and time drawn on it.

    Lets the whole camera path run with no camera: under the simulation
    controller, in tests, and when checking a new installation.
    """

    kind = "synthetic"

    def __init__(self, camera_id: str, *, width: int = 640, height: int = 480, fps: float = 10.0,
                 **common) -> None:
        super().__init__(camera_id, **common)
        self._width = int(width)
        self._height = int(height)
        self._fps = float(fps)

    def _pump(self) -> None:
        import cv2
        import numpy as np

        count = 0
        while not self._stop.is_set():
            count += 1
            image = np.full((self._height, self._width, 3), 32, np.uint8)
            x = (count * 8) % self._width
            cv2.rectangle(image, (x, 0), (min(x + 24, self._width - 1), self._height - 1), (90, 160, 60), -1)
            cv2.putText(image, f"{self.name}  frame {count}", (16, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                        (240, 240, 240), 2, cv2.LINE_AA)
            cv2.putText(image, time.strftime("%H:%M:%S"), (16, self._height - 20), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                        (240, 240, 240), 2, cv2.LINE_AA)
            encoded, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if not encoded:
                raise CameraError("JPEG encoding failed")
            self._publish(buffer.tobytes())
            self._stop.wait(1.0 / self._fps)
