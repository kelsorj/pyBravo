"""RealSense depth units, registration, device selection and failure boundaries."""

from types import SimpleNamespace

import numpy as np
import pytest

from pybravo.vision.realsense import RealSenseCamera


def _intrinsics(width, height, *, fx=123.5, fy=127.25, ppx=0.75, ppy=0.4):
    return SimpleNamespace(width=width, height=height, fx=fx, fy=fy, ppx=ppx, ppy=ppy,
                           model="brown_conrady", coeffs=[0.1, -0.2, 0.003, 0.004, 0.05])


class _VideoProfile:
    def __init__(self, width, height, *, fps=6, format="z16", stream="depth"):
        self.intrinsics = _intrinsics(width, height)
        self._fps = fps
        self._format = format
        self._stream = stream
        self.extrinsics = SimpleNamespace(rotation=[1., 0., 0., 0., 1., 0., 0., 0., 1.],
                                          translation=[0.015, 0., 0.])

    def as_video_stream_profile(self):
        return self

    def get_intrinsics(self):
        return self.intrinsics

    def width(self):
        return self.intrinsics.width

    def height(self):
        return self.intrinsics.height

    def fps(self):
        return self._fps

    def format(self):
        return self._format

    def stream_type(self):
        return self._stream

    def get_extrinsics_to(self, other):
        return self.extrinsics


class _Frame:
    def __init__(self, data, profile):
        self.data = data
        self.profile = profile
        self.number = 1

    def get_data(self):
        return self.data

    def get_profile(self):
        return self.profile

    def get_frame_number(self):
        return self.number

    def get_timestamp(self):
        return 1000.0


class _Frames:
    def __init__(self, depth, color):
        self.depth = depth
        self.color = color

    def get_depth_frame(self):
        return self.depth

    def get_color_frame(self):
        return self.color


class _Device:
    def __init__(self, serial="TEST-D435", depth_scale=0.00025):
        self.serial = serial
        self.depth_scale = depth_scale

    def supports(self, info):
        return True

    def get_info(self, info):
        return {"name": "Intel RealSense D435", "serial_number": self.serial,
                "firmware_version": "5.16.test", "usb_type_descriptor": "2.1",
                "product_line": "D400"}[info]

    def first_depth_sensor(self):
        return self

    def get_depth_scale(self):
        return self.depth_scale


class _SDK:
    """Only the SDK's public capture boundary, with inspectable input arguments."""

    stream = SimpleNamespace(depth="depth", color="color")
    format = SimpleNamespace(z16="z16", bgr8="bgr8")
    camera_info = SimpleNamespace(name="name", serial_number="serial_number",
                                  firmware_version="firmware_version",
                                  usb_type_descriptor="usb_type_descriptor", product_line="product_line")
    distortion = SimpleNamespace(brown_conrady="brown_conrady")

    def __init__(self):
        self.devices = [_Device()]
        self.native_profile = _VideoProfile(2, 2)
        self.color_profile = _VideoProfile(3, 2, format="bgr8", stream="color")
        self.aligned_profile = _VideoProfile(3, 2)
        self.native_depth = np.array([[4001, 0], [4002, 4003]], dtype=np.uint16)
        self.aligned_depth = np.array([[4001, 0, 4002], [4003, 4004, 4005]], dtype=np.uint16)
        self.color = np.full((2, 3, 3), 120, dtype=np.uint8)
        self.frames = _Frames(_Frame(self.native_depth, self.native_profile),
                              _Frame(self.color, self.color_profile))
        self.aligned = _Frames(_Frame(self.aligned_depth, self.aligned_profile),
                               self.frames.color)
        self.streams = []
        self.selected_serial = None
        self.align_target = None
        self.aligned_inputs = []
        self.stop_count = 0
        self.start_count = 0
        self.start_error = None
        self.wait_error = None
        self.align_error = None
        self.deprojection = None
        self.wait_script = []

    def context(self):
        return SimpleNamespace(query_devices=lambda: self.devices)

    def pipeline(self, *args):
        return self

    def config(self):
        return self

    def enable_device(self, serial):
        self.selected_serial = serial

    def enable_stream(self, *args):
        self.streams.append(args)

    def start(self, config):
        self.start_count += 1
        if self.start_error:
            raise self.start_error
        return self

    def get_device(self):
        return next(device for device in self.devices if device.serial == self.selected_serial)

    def get_stream(self, stream):
        return self.native_profile if stream == "depth" else self.color_profile

    def stop(self):
        self.stop_count += 1

    def align(self, target):
        self.align_target = target
        return self

    def process(self, frames):
        self.aligned_inputs.append(frames)
        if self.align_error:
            raise self.align_error
        return self.aligned

    def wait_for_frames(self, *args, **kwargs):
        if self.wait_script:
            result = self.wait_script.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        if self.wait_error:
            raise self.wait_error
        return self.frames

    def intrinsics(self):
        return SimpleNamespace()

    def rs2_deproject_pixel_to_point(self, intrinsics, pixel, depth):
        self.deprojection = (intrinsics, pixel, depth)
        return [0.0123 * depth, -0.0456 * depth, depth]


@pytest.fixture
def sdk():
    return _SDK()


@pytest.fixture
def camera(sdk):
    result = RealSenseCamera(sdk=sdk, depth_width=2, depth_height=2, color_width=3, color_height=2, fps=6)
    yield result
    result.close()


def test_capture_aligns_depth_to_color_and_keeps_native_precision(camera, sdk):
    camera.open()
    frame = camera.capture()

    assert sdk.selected_serial == "TEST-D435"
    assert sdk.align_target == "color"
    assert sdk.aligned_inputs == [sdk.frames]
    assert sdk.streams == [("depth", 2, 2, "z16", 6), ("color", 3, 2, "bgr8", 6)]
    assert frame.depth_aligned_to_color is True
    assert frame.depth_scale_m == 0.00025
    np.testing.assert_array_equal(frame.depth_raw, sdk.aligned_depth)
    np.testing.assert_array_equal(frame.native_depth_raw, sdk.native_depth)
    np.testing.assert_array_equal(frame.color, sdk.color)
    assert frame.depth.dtype == np.uint16
    assert frame.depth[0, 0] == 1000
    assert frame.depth[0, 1] == 0
    assert frame.depth_intrinsics["fx"] == 123.5
    assert frame.depth_intrinsics["fy"] == 127.25
    assert frame.depth_intrinsics["coeffs"] == [0.1, -0.2, 0.003, 0.004, 0.05]
    assert frame.native_depth_intrinsics["width"] == 2
    assert frame.color_intrinsics["width"] == 3


@pytest.mark.parametrize("options, depth_size, color_size, fps", [
    ({}, (480, 270), (424, 240), 30),
    ({"depth_width": 424, "depth_height": 240}, (424, 240), (424, 240), 30),
    ({"depth_width": 424, "depth_height": 240, "color_width": 640, "color_height": 480, "fps": 6},
     (424, 240), (640, 480), 6),
], ids=["verified_30fps_default", "explicit_depth_profile", "explicit_full_profile"])
def test_camera_uses_verified_fast_mode_by_default_and_preserves_explicit_profiles(
        sdk, options, depth_size, color_size, fps):
    # This mode was observed at ~30 fps on the attached D435 over USB 2.1.
    sdk.native_profile = _VideoProfile(*depth_size, fps=fps)
    sdk.color_profile = _VideoProfile(*color_size, fps=fps, format="bgr8", stream="color")
    camera = RealSenseCamera(sdk=sdk, **options)
    try:
        camera.open()
        assert sdk.streams == [("depth", *depth_size, "z16", fps), ("color", *color_size, "bgr8", fps)]
        assert camera.device_info["depth_profile"] == {
            "width": depth_size[0], "height": depth_size[1], "fps": fps, "format": "z16",
        }
        assert camera.device_info["color_profile"] == {
            "width": color_size[0], "height": color_size[1], "fps": fps, "format": "bgr8",
        }
    finally:
        camera.close()


def test_captured_arrays_do_not_alias_reused_sdk_buffers(camera, sdk):
    camera.open()
    frame = camera.capture()
    sdk.native_depth.fill(0)
    sdk.aligned_depth.fill(0)
    sdk.color.fill(0)

    assert frame.depth_raw[0, 0] == 4001
    assert frame.native_depth_raw[0, 0] == 4001
    assert frame.color[0, 0, 0] == 120


def test_explicit_serial_selects_intended_camera(sdk):
    sdk.devices.append(_Device(serial="SECOND-D435"))
    camera = RealSenseCamera(sdk=sdk, serial="SECOND-D435", depth_width=2, depth_height=2,
                             color_width=3, color_height=2, fps=6)
    try:
        camera.open()
        assert sdk.selected_serial == "SECOND-D435"
        assert camera.device_info["serial"] == "SECOND-D435"
    finally:
        camera.close()


@pytest.mark.parametrize("devices, serial, message", [
    ([], None, "(?i)(no|not found|connect)"),
    ([_Device(), _Device(serial="SECOND-D435")], None, "(?i)(multiple|serial|more than one)"),
    ([_Device()], "MISSING", "(?i)(missing|not found|serial)"),
])
def test_missing_or_ambiguous_device_does_not_start_pipeline(sdk, devices, serial, message):
    sdk.devices = devices
    camera = RealSenseCamera(sdk=sdk, serial=serial)
    with pytest.raises(RuntimeError, match=message):
        camera.open()
    assert sdk.start_count == 0
    assert camera.is_open is False


def test_capture_requires_open_pipeline(camera):
    with pytest.raises(RuntimeError, match="(?i)(not open|not started|closed)"):
        camera.capture()


def test_close_releases_pipeline_once_and_clears_open_state(camera, sdk):
    camera.open()
    camera.close()
    camera.close()
    assert sdk.stop_count == 1
    assert camera.is_open is False


def test_start_failure_does_not_leave_camera_open(camera, sdk):
    sdk.start_error = RuntimeError("USB transfer unavailable")
    with pytest.raises(RuntimeError, match="USB transfer unavailable"):
        camera.open()
    assert camera.is_open is False


def test_capture_propagates_usb_timeout_without_returning_old_depth(camera, sdk):
    camera.open()
    camera.capture()
    sdk.wait_error = RuntimeError("Frame did not arrive")
    with pytest.raises(RuntimeError, match="Frame did not arrive"):
        camera.capture()


def test_alignment_failure_is_not_accepted_as_registered_depth(camera, sdk):
    camera.open()
    sdk.align_error = RuntimeError("Alignment failed")
    with pytest.raises(RuntimeError, match="Alignment failed"):
        camera.capture()


def test_point_measurement_uses_unrounded_sample_and_factory_lens_model(camera, sdk):
    camera.open()
    frame = camera.capture()
    result = camera.deproject(0, 0, frame=frame)

    intrinsics, pixel, depth_m = sdk.deprojection
    assert pixel == [0, 0]
    assert depth_m == pytest.approx(1.00025)
    assert intrinsics.fx == 123.5
    assert intrinsics.fy == 127.25
    assert intrinsics.ppx == 0.75
    assert intrinsics.ppy == 0.4
    assert intrinsics.model == "brown_conrady"
    assert intrinsics.coeffs == [0.1, -0.2, 0.003, 0.004, 0.05]
    assert result["point_mm"] == pytest.approx({"x": 12.303075, "y": -45.6114, "z": 1000.25})
    assert result["depth_mm"] == pytest.approx(1000.25)
    assert result["coordinate_frame"] == "color_camera"
    assert result["serial"] == "TEST-D435"
    assert result["timestamp"] == frame.timestamp


def test_depth_hole_cannot_be_filled_from_a_neighbor_for_point_measurement(camera, sdk):
    camera.open()
    frame = camera.capture()
    with pytest.raises(ValueError, match="No valid depth"):
        camera.deproject(1, 0, frame=frame)
    assert sdk.deprojection is None


@pytest.mark.parametrize("x,y", [(-1, 0), (3, 0), (0, 2), (0.5, 0), (True, 0)])
def test_point_measurement_rejects_nonpixel_coordinates(camera, x, y):
    camera.open()
    frame = camera.capture()
    with pytest.raises(ValueError, match="(?i)(integer|outside)"):
        camera.deproject(x, y, frame=frame)


@pytest.mark.parametrize("scale", [0, -0.001, float("nan"), float("inf")])
def test_invalid_depth_scale_closes_started_pipeline(camera, sdk, scale):
    sdk.devices[0].depth_scale = scale
    with pytest.raises(RuntimeError, match="invalid depth unit scale"):
        camera.open()
    assert camera.is_open is False
    assert sdk.stop_count == 1


@pytest.mark.parametrize("missing", ["depth", "color"])
def test_incomplete_native_pair_never_reaches_alignment(camera, sdk, missing):
    camera.open()
    setattr(sdk.frames, missing, None)
    sdk.wait_script = [sdk.frames, RuntimeError("No complete pair")]
    with pytest.raises(RuntimeError, match="No complete pair"):
        camera.capture()
    assert sdk.aligned_inputs == []


@pytest.mark.parametrize("missing", ["depth", "color"])
def test_incomplete_aligned_pair_never_becomes_an_observation(camera, sdk, missing):
    camera.open()
    setattr(sdk.aligned, missing, None)
    sdk.wait_script = [sdk.frames, RuntimeError("No aligned pair")]
    with pytest.raises(RuntimeError, match="No aligned pair"):
        camera.capture()


@pytest.mark.parametrize("reused", ["depth", "color"])
def test_reusing_either_stream_cannot_refresh_a_pair(camera, sdk, reused):
    camera.open()
    camera.capture()
    sdk.frames.depth.number = 2
    sdk.frames.color.number = 2
    getattr(sdk.frames, reused).number = 1
    sdk.wait_script = [sdk.frames, RuntimeError("No fresh pair")]
    with pytest.raises(RuntimeError, match="No fresh pair"):
        camera.capture()
    assert len(sdk.aligned_inputs) == 1


def test_reopening_accepts_restarted_frame_numbers(camera, sdk):
    camera.open()
    camera.capture()
    camera.close()
    camera.open()
    frame = camera.capture()
    assert frame.depth_raw[0, 0] == 4001
    assert sdk.start_count == 2


@pytest.mark.parametrize("data", [np.ones((2, 3), np.float32), np.ones((2, 3, 1), np.uint16)])
def test_capture_rejects_malformed_aligned_depth(camera, sdk, data):
    camera.open()
    sdk.aligned.depth.data = data
    with pytest.raises(RuntimeError, match="Z16"):
        camera.capture()


def test_equal_frame_count_does_not_substitute_for_pixel_registration(camera, sdk):
    camera.open()
    sdk.aligned.depth.data = np.ones((3, 2), np.uint16)
    with pytest.raises(RuntimeError, match="registered"):
        camera.capture()


def test_missing_sdk_is_reported_without_importing_at_construction(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "pyrealsense2", None)
    camera = RealSenseCamera()
    assert camera.sdk_available is None
    with pytest.raises(RuntimeError, match="RealSense SDK could not be loaded"):
        camera.open()
    assert camera.sdk_available is False
    assert camera.is_open is False


@pytest.mark.parametrize("mismatch", ["dimensions", "fps", "format"])
def test_sdk_cannot_silently_substitute_an_unrequested_stream_profile(camera, sdk, mismatch):
    alternatives = {
        "dimensions": _VideoProfile(4, 2),
        "fps": _VideoProfile(2, 2, fps=30),
        "format": _VideoProfile(2, 2, format="disparity16"),
    }
    sdk.native_profile = alternatives[mismatch]
    with pytest.raises(RuntimeError, match="(?i)(profile|requested|stream)"):
        camera.open()
    assert camera.is_open is False
    assert sdk.stop_count == 1


def test_device_metadata_describes_the_sdk_active_profiles(camera):
    camera.open()
    assert camera.device_info["depth_profile"] == {"width": 2, "height": 2, "fps": 6, "format": "z16"}
    assert camera.device_info["color_profile"] == {"width": 3, "height": 2, "fps": 6, "format": "bgr8"}


def test_color_camera_xyz_corrects_native_z_using_full_factory_extrinsics(camera, sdk):
    # Generate the expected point forward from a known point in the depth camera.
    # A rotation/translation means aligned Z16 is not the colour camera's Z.
    theta = np.deg2rad(30)
    rotation = np.array([[np.cos(theta), 0., np.sin(theta)],
                         [0., 1., 0.],
                         [-np.sin(theta), 0., np.cos(theta)]])
    translation = np.array([0.01, -0.005, 0.04])
    native_point_m = np.array([0.1, -0.05, 1.0])
    expected_color_point_m = rotation @ native_point_m + translation
    color_ray = expected_color_point_m / expected_color_point_m[2]
    sdk.native_profile.extrinsics = SimpleNamespace(rotation=rotation.flatten(order="F").tolist(),
                                                   translation=translation.tolist())
    sdk.aligned_depth[0, 0] = 4000  # 1 m in the depth camera's coordinate frame.
    sdk.rs2_deproject_pixel_to_point = lambda intrinsics, pixel, depth: (color_ray * depth).tolist()
    camera.open()
    frame = camera.capture()

    result = camera.deproject(0, 0, frame=frame)

    assert result["point_mm"] == pytest.approx(dict(zip(("x", "y", "z"), expected_color_point_m * 1000)))
    assert result["depth_mm"] == pytest.approx(1000.0)
    assert result["native_depth_mm"] == pytest.approx(1000.0)
    assert result["color_depth_mm"] == pytest.approx(expected_color_point_m[2] * 1000)
    assert result["measurement_method"] == "aligned_depth_extrinsics_corrected"
    assert frame.depth_raw[0, 0] * frame.depth_scale_m == 1.0


@pytest.mark.parametrize("extrinsics", [
    None,
    {"rotation": [1., 0.], "translation_m": [0., 0., 0.]},
    {"rotation": [1., 0., 0., 0., 1., 0., 0., 0., 1.], "translation_m": [0., float("nan"), 0.]},
    {"rotation": [2., 0., 0., 0., 1., 0., 0., 0., 1.], "translation_m": [0., 0., 0.]},
])
def test_point_measurement_refuses_missing_or_invalid_factory_extrinsics(camera, extrinsics):
    from dataclasses import replace

    camera.open()
    frame = replace(camera.capture(), depth_to_color_extrinsics=extrinsics)
    with pytest.raises((RuntimeError, ValueError), match="(?i)(extrinsics|rotation|calibrat|transform)"):
        camera.deproject(0, 0, frame=frame)


def test_macos_usb_access_failure_is_distinct_from_missing_sdk(camera, sdk, monkeypatch):
    import sys

    def inaccessible_context():
        raise RuntimeError("cannot access depth sensor")

    monkeypatch.setattr(sys, "platform", "darwin")
    sdk.context = inaccessible_context
    with pytest.raises(RuntimeError, match="(?i)(macos|USB access)"):
        camera.open()
    assert camera.sdk_available is True
    assert camera.is_open is False
    assert camera.device_access == "blocked"
    assert camera.camera_detected is None
    assert sdk.start_count == 0
