"""A RealSense camera owned by the hub, with fresh synchronized depth frames."""

from __future__ import annotations

import math
import threading
import time

import numpy as np

from pybravo.vision.sources.base import CameraError, CameraSource


class RealSenseSource(CameraSource):
    kind = "realsense"

    def __init__(self, camera_id: str, *, serial: str | None = None, depth_width: int = 480,
                 depth_height: int = 270, color_width: int = 424, color_height: int = 240,
                 fps: int = 30, quality: int = 80, max_frame_age_s: float = 1.0,
                 camera_factory=None, **common) -> None:
        super().__init__(camera_id, **common)
        self._quality = int(quality)
        if not 0 <= self._quality <= 100:
            raise ValueError("JPEG quality must be between 0 and 100")
        self._max_frame_age_s = float(max_frame_age_s)
        if not math.isfinite(self._max_frame_age_s) or self._max_frame_age_s <= 0:
            raise ValueError("max_frame_age_s must be positive")
        self._options = dict(serial=serial, depth_width=depth_width, depth_height=depth_height,
                             color_width=color_width, color_height=color_height, fps=fps)
        self._camera_factory = camera_factory
        self._camera = None
        self._latest_camera_frame = None
        self._latest_received_monotonic = 0.0
        self._frame_condition = threading.Condition()
        self._device_info = {}
        self._sdk_available = None
        self._device_access = "unknown"
        self._camera_detected = None
        self._depth_quality = {}

    @property
    def is_open(self) -> bool:
        return self._camera is not None and self.latest_camera_frame() is not None

    @property
    def device_info(self) -> dict:
        return dict(self._device_info)

    def _clear_frame(self) -> None:
        with self._frame_condition:
            self._latest_camera_frame = None
            self._latest_received_monotonic = 0.0
            self._depth_quality = {}
            self._frame_condition.notify_all()

    def _pump(self) -> None:
        from pybravo.vision.realsense import RealSenseCamera

        self._clear_frame()
        camera = self._camera_factory() if self._camera_factory else RealSenseCamera(**self._options)
        self._camera = camera
        try:
            camera.open()
            self._device_info = camera.device_info
            self._sdk_available = getattr(camera, "sdk_available", True)
            self._device_access = getattr(camera, "device_access", "available")
            self._camera_detected = getattr(camera, "camera_detected", True)
            while not self._stop.is_set():
                frame = camera.capture()
                if self._stop.is_set():
                    break
                if frame.depth is None or not frame.depth_aligned_to_color:
                    raise RuntimeError("RealSense returned an incomplete or unregistered colour/depth pair")
                if frame.depth.shape != frame.color.shape[:2]:
                    raise RuntimeError("RealSense depth and colour dimensions do not match")
                age = time.time() - frame.timestamp
                if not math.isfinite(age) or age < -0.1 or age > self._max_frame_age_s:
                    raise RuntimeError("RealSense returned a stale frame pair")
                jpeg = frame.color_jpeg(self._quality)
                if frame.depth_raw is not None and frame.depth_scale_m is not None:
                    depth = frame.depth_raw.astype(np.float64) * frame.depth_scale_m * 1000.0
                else:
                    depth = frame.depth
                valid = depth[np.isfinite(depth) & (depth > 0)]
                quality = {"depth_valid_fraction": float(valid.size / depth.size),
                           "depth_min_mm": float(np.min(valid)) if valid.size else None,
                           "depth_median_mm": float(np.median(valid)) if valid.size else None,
                           "depth_max_mm": float(np.max(valid)) if valid.size else None}
                with self._frame_condition:
                    self._latest_camera_frame = frame
                    self._latest_received_monotonic = time.monotonic()
                    self._depth_quality = quality
                    self._frame_condition.notify_all()
                self._publish(jpeg, captured_at=frame.timestamp)
        finally:
            self._sdk_available = getattr(camera, "sdk_available", self._sdk_available)
            self._device_access = getattr(camera, "device_access", self._device_access)
            self._camera_detected = getattr(camera, "camera_detected", self._camera_detected)
            self._clear_frame()
            self._camera = None
            camera.close()

    def _interrupt(self) -> None:
        self._clear_frame()
        camera = self._camera
        if camera is not None:
            camera.close()

    def latest_camera_frame(self):
        with self._frame_condition:
            if (self._latest_camera_frame is None or
                    time.monotonic() - self._latest_received_monotonic > self._max_frame_age_s):
                return None
            age = time.time() - self._latest_camera_frame.timestamp
            if not math.isfinite(age) or age < -0.1 or age > self._max_frame_age_s:
                return None
            return self._latest_camera_frame

    def capture(self, timeout_s: float = 2.0):
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("Frame timeout must be nonnegative")
        deadline = time.monotonic() + timeout_s
        while True:
            frame = self.latest_camera_frame()
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if self._stop.is_set() or remaining <= 0:
                raise CameraError(f"Camera {self.id} has no fresh synchronized depth frame")
            with self._frame_condition:
                self._frame_condition.wait(min(remaining, 0.1))

    def deproject(self, x: int, y: int, *, frame=None) -> dict:
        frame = self.capture() if frame is None else frame
        age = time.time() - frame.timestamp
        if not math.isfinite(age) or age < -0.1 or age > self._max_frame_age_s:
            raise CameraError(f"Camera {self.id} depth frame is stale")
        camera = self._camera
        if camera is None:
            raise CameraError(f"Camera {self.id} is disconnected")
        try:
            return camera.deproject(x, y, frame=frame)
        except (RuntimeError, ValueError) as exc:
            raise CameraError(str(exc)) from exc

    def _extra_status(self) -> dict:
        frame = self.latest_camera_frame()
        return {"provider": "realsense", "sdk_available": self._sdk_available,
                "device_access": self._device_access, "camera_detected": self._camera_detected,
                "connected": frame is not None and self._connected,
                "device_info": self.device_info, "depth": frame is not None,
                "depth_aligned_to_color": frame is not None and frame.depth_aligned_to_color,
                **(self._depth_quality if frame is not None else {})}
