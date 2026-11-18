"""RealSense RGB-D capture with explicit profiles and factory calibration.

The SDK is imported only when a camera is opened. No interpolation or hole
filling is applied: invalid measurements remain invalid, including at points
outside the depth sensor's overlap with the colour camera.
"""

from __future__ import annotations

import importlib
import logging
import math
import sys
import threading
import time

import numpy as np

from pybravo.vision.camera import CameraFrame

logger = logging.getLogger(__name__)


def _positive_integer(value, name: str) -> int:
    try:
        number = int(value)
        valid = math.isfinite(float(value)) and number == float(value) and number > 0
    except (TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        raise ValueError(f"RealSense {name} must be a positive integer")
    return number


def _intrinsics(intrinsics) -> dict:
    return {
        "width": int(intrinsics.width), "height": int(intrinsics.height),
        "fx": float(intrinsics.fx), "fy": float(intrinsics.fy),
        "ppx": float(intrinsics.ppx), "ppy": float(intrinsics.ppy),
        "model": str(intrinsics.model).rsplit(".", 1)[-1],
        "coeffs": [float(value) for value in intrinsics.coeffs],
    }


def _profile(profile) -> dict:
    return {"width": int(profile.width()), "height": int(profile.height()),
            "fps": int(profile.fps()), "format": str(profile.format()).rsplit(".", 1)[-1]}


class RealSenseCamera:
    """One SDK pipeline. Only its source worker calls ``capture``."""

    def __init__(self, *, serial: str | None = None, depth_width: int = 480,
                 depth_height: int = 270, color_width: int = 424, color_height: int = 240,
                 fps: int = 30, sdk=None) -> None:
        self.serial = str(serial) if serial is not None else None
        self.depth_width = _positive_integer(depth_width, "depth_width")
        self.depth_height = _positive_integer(depth_height, "depth_height")
        self.color_width = _positive_integer(color_width, "color_width")
        self.color_height = _positive_integer(color_height, "color_height")
        self.fps = _positive_integer(fps, "fps")
        self._sdk = sdk
        self._sdk_available: bool | None = True if sdk is not None else None
        self._pipeline = None
        self._align = None
        self._state_lock = threading.Lock()
        self._device_info: dict = {}
        self._last_pair: tuple[int, int] | None = None
        self._scale = None
        self._native_intrinsics = None
        self._color_intrinsics = None
        self._extrinsics = None
        self._device_access = "unknown"
        self._camera_detected: bool | None = None

    @property
    def sdk_available(self) -> bool | None:
        return self._sdk_available

    @property
    def device_access(self) -> str:
        return self._device_access

    @property
    def camera_detected(self) -> bool | None:
        return self._camera_detected

    @property
    def is_open(self) -> bool:
        return self._pipeline is not None

    @property
    def device_info(self) -> dict:
        return dict(self._device_info)

    def _load_sdk(self):
        if self._sdk is None:
            try:
                self._sdk = importlib.import_module("pyrealsense2")
            except (ImportError, OSError) as exc:
                self._sdk_available = False
                raise RuntimeError(
                    "RealSense SDK could not be loaded. Install pyrealsense2 for the Python "
                    "interpreter running the vision service (macOS may require a source build). "
                    f"SDK error: {exc}"
                ) from exc
            self._sdk_available = True
        return self._sdk

    def open(self) -> None:
        if self.is_open:
            return
        rs = self._load_sdk()
        try:
            devices = list(rs.context().query_devices())
        except RuntimeError as exc:
            self._device_access = "blocked"
            self._camera_detected = None
            if sys.platform == "darwin":
                raise RuntimeError(
                    "RealSense SDK is installed, but macOS could not access the USB depth sensor. "
                    "Run the dedicated vision service with the USB access required by the "
                    "RealSense macOS installation instructions; close other camera applications. "
                    f"Camera presence could not be checked. SDK error: {exc}"
                ) from exc
            raise RuntimeError(f"RealSense SDK could not access devices; camera presence is unknown: {exc}") from exc
        self._device_access = "enumerated"
        self._camera_detected = bool(devices)
        serials = [device.get_info(rs.camera_info.serial_number) for device in devices]
        if self.serial is not None and self.serial not in serials:
            raise RuntimeError(f"RealSense serial {self.serial!r} is not connected")
        if not devices:
            raise RuntimeError("No RealSense depth camera is connected")
        if self.serial is None and len(devices) != 1:
            raise RuntimeError("More than one RealSense camera is connected; configure its serial")
        serial = self.serial if self.serial is not None else serials[0]
        config = rs.config()
        config.enable_device(serial)
        config.enable_stream(rs.stream.depth, self.depth_width, self.depth_height, rs.format.z16, self.fps)
        config.enable_stream(rs.stream.color, self.color_width, self.color_height, rs.format.bgr8, self.fps)
        pipeline = rs.pipeline()
        started = False
        try:
            profile = pipeline.start(config)
            started = True
            device = profile.get_device()
            scale = float(device.first_depth_sensor().get_depth_scale())
            if not math.isfinite(scale) or scale <= 0:
                raise RuntimeError("RealSense reported an invalid depth unit scale")
            depth_profile = profile.get_stream(rs.stream.depth).as_video_stream_profile()
            color_profile = profile.get_stream(rs.stream.color).as_video_stream_profile()
            depth_settings, color_settings = _profile(depth_profile), _profile(color_profile)
            expected_depth = {"width": self.depth_width, "height": self.depth_height,
                              "fps": self.fps, "format": "z16"}
            expected_color = {"width": self.color_width, "height": self.color_height,
                              "fps": self.fps, "format": "bgr8"}
            if depth_settings != expected_depth or color_settings != expected_color:
                raise RuntimeError(f"SDK selected unexpected profiles: depth {depth_settings}, color {color_settings}")
            native_intrinsics = _intrinsics(depth_profile.get_intrinsics())
            color_intrinsics = _intrinsics(color_profile.get_intrinsics())
            extrinsics = depth_profile.get_extrinsics_to(color_profile)
            self._extrinsics = {
                "rotation": [float(value) for value in extrinsics.rotation],
                "translation_m": [float(value) for value in extrinsics.translation],
            }
            info = {"serial": serial}
            for key, attribute in (("name", "name"), ("firmware", "firmware_version"),
                                   ("usb_type", "usb_type_descriptor")):
                try:
                    info[key] = device.get_info(getattr(rs.camera_info, attribute))
                except (RuntimeError, AttributeError):
                    info[key] = None
            info.update({
                "provider": "realsense", "depth_scale_m": scale,
                "depth_profile": depth_settings, "color_profile": color_settings,
                "native_depth_intrinsics": native_intrinsics, "color_intrinsics": color_intrinsics,
                "depth_to_color_extrinsics": self._extrinsics,
            })
            self._align = rs.align(rs.stream.color)
            self._scale = scale
            self._native_intrinsics = native_intrinsics
            self._color_intrinsics = color_intrinsics
            self._device_info = info
            self._device_access = "available"
            self._last_pair = None
            with self._state_lock:
                self._pipeline = pipeline
            logger.info("RealSense %s connected (serial %s, USB %s)", info.get("name"), serial,
                        info.get("usb_type"))
        except Exception as exc:
            if started:
                pipeline.stop()
            raise RuntimeError(
                f"RealSense could not open depth {self.depth_width}x{self.depth_height} and "
                f"color {self.color_width}x{self.color_height} at {self.fps} fps: {exc}"
            ) from exc

    def close(self) -> None:
        with self._state_lock:
            pipeline, self._pipeline = self._pipeline, None
        if pipeline is not None:
            pipeline.stop()

    def capture(self, timeout_s: float = 2.0) -> CameraFrame:
        pipeline = self._pipeline
        if pipeline is None:
            raise RuntimeError("RealSense camera is not open")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Frame timeout must be positive")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            frames = pipeline.wait_for_frames(remaining_ms)
            native_depth = frames.get_depth_frame()
            color = frames.get_color_frame()
            if not native_depth or not color:
                continue
            pair = (int(native_depth.get_frame_number()), int(color.get_frame_number()))
            # A reused colour frame would look fresh while its geometry was old.
            if self._last_pair is not None and (pair[0] == self._last_pair[0] or pair[1] == self._last_pair[1]):
                continue
            aligned = self._align.process(frames)
            depth = aligned.get_depth_frame()
            aligned_color = aligned.get_color_frame()
            if not depth or not aligned_color:
                continue
            raw = np.asanyarray(depth.get_data()).copy()
            native_raw = np.asanyarray(native_depth.get_data()).copy()
            bgr = np.asanyarray(aligned_color.get_data()).copy()
            if raw.dtype != np.uint16 or raw.ndim != 2 or native_raw.dtype != np.uint16:
                raise RuntimeError("RealSense depth frame is not a Z16 image")
            if bgr.dtype != np.uint8 or bgr.ndim != 3 or bgr.shape[2] != 3 or raw.shape != bgr.shape[:2]:
                raise RuntimeError("RealSense depth could not be registered to the colour image")
            depth_intrinsics = _intrinsics(depth.profile.as_video_stream_profile().get_intrinsics())
            millimetres = raw.astype(np.float64) * self._scale * 1000.0
            # The legacy representation is integer mm; retain the untouched raw
            # samples alongside it for all quantitative point measurements.
            legacy = np.where(millimetres <= 65535, np.rint(millimetres), 0).astype(np.uint16)
            for array in (raw, native_raw, bgr, legacy):
                array.setflags(write=False)
            self._last_pair = pair
            return CameraFrame(
                bgr, legacy, time.time(), depth_raw=raw, depth_scale_m=self._scale,
                depth_intrinsics=depth_intrinsics, native_depth_raw=native_raw,
                native_depth_intrinsics=self._native_intrinsics, color_intrinsics=self._color_intrinsics,
                depth_to_color_extrinsics=self._extrinsics, depth_aligned_to_color=True,
            )
        raise RuntimeError("Timed out waiting for a fresh, synchronized RealSense colour/depth pair")

    def deproject(self, x: int, y: int, *, frame: CameraFrame | None = None) -> dict:
        """Measure a pixel in the colour camera's optical frame (millimetres).

        Axes are +X right, +Y down, +Z forward. This is not the robot/deck frame.
        No neighbouring depth is substituted for a missing sample. ``depth_mm``
        is the original sensor Z, also returned explicitly as ``native_depth_mm``.
        ``point_mm`` and ``color_depth_mm`` use the colour camera's coordinate
        frame, corrected for the two sensors' factory-calibrated transform.
        """
        frame = self.capture() if frame is None else frame
        if (not frame.depth_aligned_to_color or frame.depth_raw is None
                or frame.depth_intrinsics is None or frame.depth_scale_m is None):
            raise RuntimeError("Frame has no registered factory-calibrated depth")
        try:
            valid_pixels = (not isinstance(x, bool) and not isinstance(y, bool)
                            and math.isfinite(float(x)) and math.isfinite(float(y))
                            and int(x) == x and int(y) == y)
        except (TypeError, ValueError, OverflowError):
            valid_pixels = False
        if not valid_pixels:
            raise ValueError("Depth pixel coordinates must be integers")
        x, y = int(x), int(y)
        height, width = frame.depth_raw.shape
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Depth pixel is outside the colour image")
        depth_m = float(frame.depth_raw[y, x]) * frame.depth_scale_m
        if not math.isfinite(depth_m) or depth_m <= 0:
            raise ValueError("No valid depth at this pixel")
        rs = self._load_sdk()
        intrinsics = rs.intrinsics()
        for field in ("width", "height", "fx", "fy", "ppx", "ppy", "coeffs"):
            setattr(intrinsics, field, frame.depth_intrinsics[field])
        intrinsics.model = getattr(rs.distortion, frame.depth_intrinsics["model"])
        ray = np.asarray(rs.rs2_deproject_pixel_to_point(intrinsics, [x, y], depth_m), dtype=float) / depth_m
        if ray.shape != (3,) or not np.isfinite(ray).all() or not math.isclose(float(ray[2]), 1.0, abs_tol=1e-5):
            raise ValueError("Factory intrinsics did not produce a valid colour ray")
        # rs.align moves native Z16 samples into the colour raster without
        # changing their Z coordinate. Its synthetic intrinsics alone therefore
        # cannot express the colour camera's metric point. With Pc = zc * ray
        # and Pd = R.T @ (Pc - t), solve Pd.z = measured native depth for zc.
        # SDK extrinsic rotations are serialized in column-major order.
        extrinsics = frame.depth_to_color_extrinsics or {}
        try:
            rotation = np.asarray(extrinsics["rotation"], dtype=float).reshape((3, 3), order="F")
            translation = np.asarray(extrinsics["translation_m"], dtype=float)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Frame has no valid factory depth-to-colour transform") from exc
        if (translation.shape != (3,) or not np.isfinite(rotation).all()
                or not np.isfinite(translation).all()
                or not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-4)
                or not math.isclose(float(np.linalg.det(rotation)), 1.0, abs_tol=1e-4)):
            raise ValueError("Frame has no valid factory depth-to-colour transform")
        projection = float(rotation[:, 2] @ ray)
        numerator = depth_m + float(rotation[:, 2] @ translation)
        if not math.isfinite(projection) or projection <= 0 or not math.isfinite(numerator) or numerator <= 0:
            raise ValueError("Depth measurement does not intersect a forward colour ray")
        color_depth_m = numerator / projection
        xyz = color_depth_m * ray
        if not np.isfinite(xyz).all():
            raise ValueError("Depth measurement produced an invalid colour point")
        return {
            "pixel": {"x": x, "y": y}, "depth_mm": depth_m * 1000.0,
            "native_depth_mm": depth_m * 1000.0, "color_depth_mm": color_depth_m * 1000.0,
            "point_mm": {axis: float(value) * 1000.0 for axis, value in zip(("x", "y", "z"), xyz)},
            "coordinate_frame": "color_camera", "timestamp": frame.timestamp,
            "serial": self._device_info.get("serial"),
            "measurement_method": "aligned_depth_extrinsics_corrected",
            "measurement_note": "Aligned pixels are resampled from the native depth raster; "
                                "factory geometry does not guarantee measurement accuracy.",
        }
