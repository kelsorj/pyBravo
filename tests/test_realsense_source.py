"""Hub depth consumers only receive fresh, paired RealSense observations."""

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from pybravo.vision.camera import CameraFrame
from pybravo.vision.config import CameraConfig, camera_config_from_dict
from pybravo.vision.sources import CameraError, create_source
from pybravo.vision.sources.realsense import RealSenseSource


class _Camera:
    def __init__(self, frame):
        self.frame = frame
        self.is_open = False
        self.device_info = {"name": "RealSense D435", "serial": "TEST-D435", "usb_type": "2.1"}
        self.reads = 0
        self.release = threading.Event()
        self.closed = threading.Event()
        self.deprojection = None
        self.open_error = None

    def open(self):
        if self.open_error:
            raise self.open_error
        self.is_open = True

    def capture(self, timeout_s=2):
        self.reads += 1
        if self.reads > 1:
            self.release.wait(3)
            raise RuntimeError("USB disconnected")
        return self.frame

    def close(self):
        self.is_open = False
        self.closed.set()

    def deproject(self, x, y, *, frame=None):
        self.deprojection = (frame, x, y)
        return {"x_mm": 12.3, "y_mm": -45.6, "z_mm": 1000.25}


@pytest.fixture
def frame():
    return CameraFrame(color=np.full((2, 3, 3), 90, np.uint8),
                       depth=np.array([[1000, 0, 1001], [1002, 1003, 1004]], np.uint16),
                       timestamp=time.time(), depth_raw=np.array([[4001, 0, 4002], [4003, 4004, 4005]], np.uint16),
                       depth_scale_m=0.00025, depth_aligned_to_color=True)


@pytest.fixture
def running_source(frame):
    camera = _Camera(frame)
    source = RealSenseSource("back", name="Back camera", roles=["depth", "deck_overview"],
                            camera_factory=lambda: camera, max_frame_age_s=10)
    source.start()
    try:
        assert source.ring.wait_newer(None, timeout_s=3) is not None
        yield source, camera
    finally:
        camera.release.set()
        source.stop()


def test_camera_configuration_builds_realsense_source_without_opening_hardware():
    config = camera_config_from_dict({"id": "back", "kind": "realsense", "roles": ["depth"],
                                      "serial": "TEST-D435", "depth_width": 424, "depth_height": 240,
                                      "color_width": 640, "color_height": 480, "fps": 6})
    source = create_source(config)
    assert isinstance(source, RealSenseSource)
    assert source.status()["connected"] is False
    assert source.latest_camera_frame() is None


@pytest.mark.parametrize("options, depth_size, color_size, fps", [
    ({}, (480, 270), (424, 240), 30),
    ({"depth_width": 424, "depth_height": 240}, (424, 240), (424, 240), 30),
    ({"depth_width": 424, "depth_height": 240, "color_width": 640, "color_height": 480, "fps": 6},
     (424, 240), (640, 480), 6),
], ids=["verified_30fps_default", "explicit_depth_profile", "explicit_full_profile"])
def test_hub_passes_verified_fast_default_or_explicit_profile_to_provider(
        frame, monkeypatch, options, depth_size, color_size, fps):
    camera = _Camera(frame)
    camera.open_error = RuntimeError("test stops before accessing hardware")
    constructed = []

    def provider(**kwargs):
        constructed.append(kwargs)
        return camera

    monkeypatch.setattr("pybravo.vision.realsense.RealSenseCamera", provider)
    source = create_source(CameraConfig("back", "realsense", options=options))
    with pytest.raises(RuntimeError, match="test stops before accessing hardware"):
        source._pump()

    assert constructed == [{
        "serial": None, "depth_width": depth_size[0], "depth_height": depth_size[1],
        "color_width": color_size[0], "color_height": color_size[1], "fps": fps,
    }]
    assert camera.closed.is_set()


def test_live_source_publishes_rgb_and_keeps_same_depth_observation(running_source, frame):
    source, camera = running_source
    assert source.ring.latest().size == (3, 2)
    assert source.capture() is frame
    assert source.latest_camera_frame() is frame
    assert source.is_open is True
    assert source.device_info["serial"] == "TEST-D435"
    assert source.status()["depth"] is True
    assert source.status()["roles"] == ["depth", "deck_overview"]


def test_stopped_source_never_returns_cached_depth(running_source):
    source, camera = running_source
    camera.release.set()
    source.stop()
    assert camera.closed.is_set()
    assert source.latest_camera_frame() is None
    assert source.is_open is False
    assert source.status()["depth"] is False
    with pytest.raises(CameraError, match="(?i)(fresh|unavailable|frame|closed)"):
        source.capture(timeout_s=0)


def test_source_rejects_expired_observation_without_fabricating_a_new_timestamp(running_source, monkeypatch):
    source, camera = running_source
    expired = time.monotonic() + 60
    monkeypatch.setattr("pybravo.vision.sources.realsense.time",
                        SimpleNamespace(time=time.time, monotonic=lambda: expired))
    assert source.latest_camera_frame() is None
    assert source.is_open is False
    assert source.status()["depth"] is False
    with pytest.raises(CameraError, match="(?i)(fresh|unavailable|frame|closed)"):
        source.capture(timeout_s=0)


def test_deprojection_uses_the_exact_visible_frame(running_source, frame):
    source, camera = running_source
    result = source.deproject(2, 1)
    assert camera.deprojection == (frame, 2, 1)
    assert result["z_mm"] == 1000.25


def test_source_before_first_pair_reports_depth_unavailable():
    source = create_source(CameraConfig("back", "realsense"))
    assert source.is_open is False
    assert source.status()["depth"] is False
    with pytest.raises(CameraError, match="(?i)(fresh|unavailable|frame|closed)"):
        source.capture(timeout_s=0)


def test_depth_statistics_use_native_units_and_exclude_invalid_holes(running_source):
    source, camera = running_source
    status = source.status()
    assert status["depth_valid_fraction"] == pytest.approx(5 / 6)
    assert status["depth_min_mm"] == pytest.approx(1000.25)
    assert status["depth_median_mm"] == pytest.approx(1000.75)
    assert status["depth_max_mm"] == pytest.approx(1001.25)


@pytest.mark.parametrize("bad_frame", ["depth_missing", "unaligned", "wrong_size", "old", "future"])
def test_invalid_first_pair_is_never_published_and_camera_is_closed(frame, bad_frame):
    from dataclasses import replace

    changes = {
        "depth_missing": {"depth": None},
        "unaligned": {"depth_aligned_to_color": False},
        "wrong_size": {"depth": np.ones((3, 2), np.uint16)},
        "old": {"timestamp": time.time() - 60},
        "future": {"timestamp": time.time() + 60},
    }
    camera = _Camera(replace(frame, **changes[bad_frame]))
    source = RealSenseSource("back", camera_factory=lambda: camera)
    with pytest.raises(RuntimeError, match="(?i)(pair|dimensions)"):
        source._pump()
    assert source.ring.latest() is None
    assert source.latest_camera_frame() is None
    assert camera.closed.is_set()


def test_connection_failure_still_closes_camera_and_clears_depth(frame):
    camera = _Camera(frame)
    camera.open_error = RuntimeError("USB inaccessible")
    source = RealSenseSource("back", camera_factory=lambda: camera)
    with pytest.raises(RuntimeError, match="USB inaccessible"):
        source._pump()
    assert camera.closed.is_set()
    assert source.latest_camera_frame() is None
    assert source.status()["depth"] is False


def test_point_measurement_rejects_stale_explicit_frame(running_source, frame):
    from dataclasses import replace

    source, camera = running_source
    stale = replace(frame, timestamp=time.time() - 60)
    with pytest.raises(CameraError, match="stale"):
        source.deproject(0, 0, frame=stale)
    assert camera.deprojection is None


def test_usb_access_failure_preserves_diagnostics_without_claiming_no_camera(frame):
    camera = _Camera(frame)
    camera.open_error = RuntimeError("macOS could not access the USB depth sensor")
    camera.sdk_available = True
    camera.device_access = "blocked"
    camera.camera_detected = None
    source = RealSenseSource("back", camera_factory=lambda: camera)
    with pytest.raises(RuntimeError, match="macOS"):
        source._pump()
    status = source.status()
    assert status["sdk_available"] is True
    assert status["device_access"] == "blocked"
    assert status["camera_detected"] is None
    assert status["depth"] is False
    assert status["connected"] is False
