"""Depth selection and calibration boundaries without opening USB devices."""

import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from pybravo import vision_service as service
from pybravo.vision.calibration import ROI, DeckCalibration
from pybravo.vision.camera import CameraFrame
from pybravo.vision.config import CameraConfig


class PairedSource:
    def __init__(self):
        self.device_info = {
            "name": "RealSense test camera", "serial": "test-123", "usb_type": "2.1",
            "color_profile": {"width": 4, "height": 4, "fps": 6},
            "depth_profile": {"width": 4, "height": 4, "fps": 6},
        }
        self.frame = CameraFrame(
            color=np.zeros((4, 4, 3), dtype=np.uint8),
            depth=np.full((4, 4), 120, dtype=np.uint16), timestamp=time.time(),
            depth_aligned_to_color=True,
        )
        self.frame.depth[0, :] = 0
        self.error = None

    def capture(self):
        if self.error:
            raise RuntimeError(self.error)
        return self.frame

    def status(self):
        return {"sdk_available": True, "last_frame_age_s": 0.1, "last_error": self.error}

    def deproject(self, x, y, *, frame):
        assert frame is self.frame
        if frame.depth[y, x] == 0:
            raise ValueError("No valid depth at this pixel")
        return {"point_mm": {"x": 1.2, "y": 2.3, "z": 120.0}, "depth_mm": 120.0,
                "coordinate_frame": "color_camera", "timestamp": frame.timestamp}


@pytest.fixture
def selected(monkeypatch, tmp_path):
    source = PairedSource()
    config = CameraConfig(id="back", kind="realsense", name="Back depth", roles=["depth", "deck_overview"])
    configs = [config]
    hub = SimpleNamespace(
        configs=lambda: configs, get=lambda camera_id: source,
        list=lambda: [{"id": "back", **source.status()}],
    )
    monkeypatch.setattr(service.hub_api, "get_hub", lambda: hub)
    monkeypatch.setattr(service, "_camera_source", None)
    monkeypatch.setattr(service, "_preview_cache", {})
    monkeypatch.setattr(service, "_CALIBRATION_PATH", tmp_path / "calibration.yaml")
    monkeypatch.setattr(service, "load_calibration", lambda: None)
    monkeypatch.setattr(service, "create_camera_source", lambda **kw: pytest.fail("must reuse the selected hub pipeline"))
    return source, config, configs


def complete_calibration(identity=None):
    return DeckCalibration(
        rois={i: ROI([[0, 0], [3, 0], [3, 3], [0, 3]]) for i in range(1, 10)},
        depth_baselines={i: 120.0 for i in range(1, 10)}, image_width=4, image_height=4,
        camera_identity=identity,
    )


def test_selected_depth_reuses_hub_and_does_not_fall_back(selected, monkeypatch):
    source, _, _ = selected
    assert service._get_camera().capture() is source.frame
    source.error = "device disconnected"
    monkeypatch.setenv("PYBRAVO_VISION_STATIC_IMAGE", "old-photo.png")
    status = service._camera_status()
    assert not status["camera_available"]
    assert status["provider"] == "realsense"
    assert status["sdk_available"] is True
    assert "disconnected" in status["message"]


def test_missing_and_ambiguous_configured_depth_fail_closed(selected, monkeypatch):
    _, _, configs = selected
    configs.append(CameraConfig(id="other", kind="orbbec", roles=["depth"]))
    assert "More than one" in service._camera_status()["message"]
    configs.pop()
    def missing(camera_id):
        raise KeyError(camera_id)
    service.hub_api.get_hub().get = missing
    assert "unavailable" in service._camera_status()["message"]


def test_color_only_camera_cannot_supply_the_depth_role(selected):
    _, config, _ = selected
    config.kind = "uvc"
    assert "does not supply depth" in service._camera_status()["message"]


async def test_status_uses_live_sdk_and_depth_and_marks_old_calibration(selected, monkeypatch):
    service._CALIBRATION_PATH.write_text(yaml.safe_dump({"sdk_status": {"sdk_available": False}}))
    monkeypatch.setattr(service, "load_calibration", lambda: complete_calibration())
    response = await service.status()
    assert response["camera"]["sdk_available"] is True
    assert response["camera"]["depth"]["valid_fraction"] == 0.75
    assert response["camera"]["depth"]["median_mm"] == 120
    assert response["camera"]["device_info"]["serial"] == "test-123"
    assert response["calibration"]["camera_match"]["compatible"] is False


async def test_unavailable_selected_sensor_cannot_claim_legacy_calibration_matches(selected, monkeypatch):
    source, _, _ = selected
    source.error = "SDK installed; USB access is blocked"
    monkeypatch.setattr(service, "load_calibration", lambda: complete_calibration())
    response = await service.status()
    assert response["camera"]["sdk_available"] is True
    assert response["calibration"]["camera_match"]["compatible"] is False
    assert "no fresh sensor identity" in response["calibration"]["camera_match"]["reason"]
    assert (await service.calibration())["calibrated"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed for the browser state regression")
def test_initial_ui_waits_for_status_then_distinguishes_usb_access_from_missing_sdk():
    html = (Path(__file__).parents[1] / "frontend" / "vision_calibration.html").read_text()
    state = html[html.index("    const uiState = {"):html.index("    let latestPreviewUrls")]
    functions = html[html.index("    function setText("):html.index("    async function startService(")]
    payload = {
        "camera": {"sdk_available": True, "camera_available": False, "configured_depth": True,
                   "provider": "realsense", "device_access": "blocked", "message": "USB access blocked"},
        "calibration": {"rois_complete": True, "baselines_defined": 9,
                        "camera_match": {"compatible": False, "reason": "Camera identity unavailable"}},
    }
    script = """
const elements = new Map();
const document = {getElementById(id) {if (!elements.has(id)) elements.set(id, {}); return elements.get(id);}};
""" + state + functions + "\nconst api = async () => (" + json.dumps(payload) + ");\n" + """
uiState.featureEnabled = true;
uiState.serviceReachable = true;
updateCurrentState();
const pending = document.getElementById('state-headline').textContent;
await refreshStatus();
console.log(JSON.stringify({pending, ready: document.getElementById('state-headline').textContent,
    sdk: uiState.sdkLoaded, calibrated: uiState.calibrationLoaded,
    verifyDisabled: document.getElementById('btn-verify-deck').disabled}));
"""
    result = subprocess.run(["node", "--input-type=module"], input=script, text=True,
                            capture_output=True, check=True)
    assert json.loads(result.stdout) == {
        "pending": "Checking Depth Camera", "ready": "Camera Access Blocked", "sdk": True,
        "calibrated": False, "verifyDisabled": True,
    }


@pytest.mark.parametrize("changed", ["serial", "provider", "geometry"])
def test_calibration_is_bound_to_actual_sensor_and_stream(selected, changed):
    source, config, _ = selected
    identity = service._camera_identity(service._get_camera(), source.frame)
    calibration = DeckCalibration.from_dict(complete_calibration(identity).to_dict())
    assert service._calibration_match(calibration, identity)["compatible"]
    if changed == "serial":
        source.device_info["serial"] = "another-camera"
    elif changed == "provider":
        config.kind = "orbbec"
    else:
        source.device_info["depth_profile"]["width"] = 848
    current = service._camera_identity(service._get_camera(), source.frame)
    assert not service._calibration_match(calibration, current)["compatible"]


async def test_unrelated_calibration_cannot_verify_detect_or_capture_baselines(selected, monkeypatch):
    calibration = complete_calibration()
    monkeypatch.setattr(service, "load_calibration", lambda: calibration)
    monkeypatch.setattr(service, "save_calibration", lambda _: pytest.fail("old calibration must remain untouched"))
    monkeypatch.setattr(service, "detect_occupancy", lambda *args: pytest.fail("must reject before detection"))
    response = service._verify_scene({"slots": [{"location": 1, "expected_labware": None}]})
    assert response["summary"]["status"] == "calibration_mismatch"
    assert response["summary"]["pass"] is False
    assert (await service.detect()).status_code == 409
    assert (await service.api_capture_baselines(service.CaptureBaselineRequest())).status_code == 409
    assert calibration.depth_baselines == {i: 120.0 for i in range(1, 10)}


async def test_explicit_new_calibration_archives_old_and_binds_new_sensor(selected, monkeypatch, tmp_path):
    source, _, _ = selected
    previous = complete_calibration().to_dict()
    service._CALIBRATION_PATH.write_text(yaml.safe_dump({"vision_rois": previous, "unrelated": "keep"}))
    saved = []
    def reference(image, filename):
        saved.append(filename)
        return tmp_path / filename
    monkeypatch.setattr(service, "save_reference_image", reference)
    result = await service.run_calibration(service.CalibrationRunRequest())
    raw = yaml.safe_load(service._CALIBRATION_PATH.read_text())
    assert result["ok"]
    assert raw["unrelated"] == "keep"
    assert raw["calibration_history"][0]["vision_rois"] == previous
    assert raw["vision_rois"]["rois"] == {}
    assert "depth_baselines" not in raw["vision_rois"]
    assert raw["vision_rois"]["camera_identity"]["serial"] == source.device_info["serial"]
    assert saved[0] != "deck_reference.png"


async def test_failed_new_camera_never_overwrites_calibration(selected):
    source, _, _ = selected
    original = "vision_rois: {image_width: 123}\n"
    service._CALIBRATION_PATH.write_text(original)
    source.error = "no USB device"
    response = await service.run_calibration(service.CalibrationRunRequest())
    assert response.status_code == 503
    assert service._CALIBRATION_PATH.read_text() == original


async def test_ambiguous_depth_selection_does_not_start_a_calibration(selected):
    _, _, configs = selected
    configs.append(CameraConfig(id="other", kind="orbbec", roles=["depth"]))
    response = await service.run_calibration(service.CalibrationRunRequest())
    assert response.status_code == 503
    assert not service._CALIBRATION_PATH.exists()


async def test_point_uses_one_exact_pair_and_reports_invalid_depth(selected):
    source, _, _ = selected
    response = await service.depth_point(x=1, y=1)
    data = json.loads(response.body)
    assert data["point_mm"] == {"x": 1.2, "y": 2.3, "z": 120.0}
    assert data["captured_at"] == source.frame.timestamp
    assert data["coordinate_frame"] == "color_camera"
    assert (await service.depth_point(x=10, y=1)).status_code == 400
    missing = await service.depth_point(x=1, y=0)
    assert missing.status_code == 503
    assert "No valid depth" in json.loads(missing.body)["message"]


def test_all_invalid_depth_reports_zero_coverage(selected):
    source, _, _ = selected
    source.frame.depth[:] = 0
    state = service._camera_status()
    assert state["camera_available"]
    assert state["depth"]["available"] is False
    assert state["depth"]["valid_fraction"] == 0
    assert state["depth"]["median_mm"] is None


def test_depth_statistics_preserve_native_scale_precision(selected):
    source, _, _ = selected
    source.frame.depth_raw = np.full((4, 4), 1205, dtype=np.uint16)
    source.frame.depth_scale_m = 0.0001
    assert service._camera_status()["depth"]["median_mm"] == pytest.approx(120.5)


def test_status_separates_native_field_of_view_and_coverage_from_aligned(selected):
    source, _, _ = selected
    source.frame.depth_scale_m = 0.0001
    source.frame.native_depth_raw = np.full((2, 6), 1205, dtype=np.uint16)
    source.frame.native_depth_raw[0, :] = 0
    source.frame.native_depth_intrinsics = {"width": 6, "height": 2, "fx": 3, "fy": 3, "ppx": 2.5, "ppy": 0.5}
    source.frame.depth_intrinsics = {"width": 4, "height": 4, "fx": 4, "fy": 4, "ppx": 1.5, "ppy": 1.5}
    state = service._camera_status()
    assert state["native_depth"]["size"] == [6, 2]
    assert state["native_depth"]["valid_fraction"] == 0.5
    assert state["native_depth"]["median_mm"] == pytest.approx(120.5)
    assert state["native_depth"]["fov"]["horizontal_deg"] == pytest.approx(90.0)
    assert state["native_depth"]["aligned_to_color"] is False
    assert state["depth"]["size"] == [4, 4]
    assert state["depth"]["valid_fraction"] == 0.75
    assert state["depth"]["fov"]["horizontal_deg"] < 60


async def test_native_preview_requires_native_samples_and_exposes_capture_stamp(selected):
    source, _, _ = selected
    response = await service.preview_native_depth()
    assert response.status_code == 503
    assert (await service.stream_preview_native_depth()).status_code == 503
    source.frame.native_depth_raw = np.full((2, 6), 120, dtype=np.uint16)
    source.frame.depth_scale_m = 0.001
    source.frame.timestamp += 1.0 / 30.0
    response = await service.preview_native_depth()
    assert response.status_code == 200
    assert float(response.headers["x-capture-timestamp"]) == pytest.approx(source.frame.timestamp)
    assert int(response.headers["x-frame-number"]) > 0


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed for the browser preview regression")
def test_depth_preview_toggle_uses_separate_native_and_aligned_routes():
    html = (Path(__file__).parents[1] / "frontend" / "vision_calibration.html").read_text()
    function = html[html.index("    function loadDepthPreview()"):html.index("    async function loadPreview()")]
    script = """
const elements = new Map([['depth-preview-mode', {value: 'native'}]]);
const document = {getElementById(id) {if (!elements.has(id)) elements.set(id, {}); return elements.get(id);}};
const routes = [];
function setText(id, value) {document.getElementById(id).textContent = value;}
function setPreviewStream(...args) {routes.push(args);}
""" + function + """
loadDepthPreview();
const nativeLabel = document.getElementById('depth-preview-label').textContent;
document.getElementById('depth-preview-mode').value = 'aligned';
loadDepthPreview();
console.log(JSON.stringify({routes, nativeLabel, alignedLabel: document.getElementById('depth-preview-label').textContent}));
"""
    result = subprocess.run(["node", "--input-type=module"], input=script, text=True,
                            capture_output=True, check=True)
    data = json.loads(result.stdout)
    assert [row[0] for row in data["routes"]] == ["/api/vision/stream/depth/native", "/api/vision/stream/depth"]
    assert {row[1] for row in data["routes"]} == {"preview-frame-depth"}
    assert "full sensor" in data["nativeLabel"]
    assert "aligned to RGB" in data["alignedLabel"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed for the browser preview regression")
def test_older_running_service_uses_aligned_until_native_preview_is_available():
    html = (Path(__file__).parents[1] / "frontend" / "vision_calibration.html").read_text()
    state = html[html.index("    const uiState = {"):html.index("    let latestPreviewUrls")]
    functions = html[html.index("    function setText("):html.index("    async function startService(")]
    preview = html[html.index("    function loadDepthPreview()"):html.index("    async function loadPreview()")]
    script = """
const elements = new Map([['depth-preview-mode', {value: 'native'}]]);
const document = {getElementById(id) {if (!elements.has(id)) elements.set(id, {}); return elements.get(id);}};
const routes = [];
function setPreviewStream(path) {routes.push(path);}
const payload = {camera: {camera_available: true, sdk_available: true, mode: 'realsense',
    depth: {available: true, aligned_to_color: true}}, calibration: {}};
const api = async () => payload;
""" + state + functions + preview + """
await refreshStatus();
const old = {value: document.getElementById('depth-preview-mode').value,
    disabled: document.getElementById('depth-preview-native').disabled};
payload.camera.native_depth = {supported: true, valid_fraction: 0.9};
await refreshStatus();
console.log(JSON.stringify({old, current: document.getElementById('depth-preview-mode').value,
    disabled: document.getElementById('depth-preview-native').disabled, routes}));
"""
    result = subprocess.run(["node", "--input-type=module"], input=script, text=True,
                            capture_output=True, check=True)
    assert json.loads(result.stdout) == {
        "old": {"value": "aligned", "disabled": True}, "current": "native", "disabled": False,
        "routes": ["/api/vision/stream/depth", "/api/vision/stream/depth/native"],
    }


def test_invalid_depth_cannot_verify_an_empty_deck_via_color_fallback(selected, monkeypatch):
    source, _, _ = selected
    identity = service._camera_identity(service._get_camera(), source.frame)
    monkeypatch.setattr(service, "load_calibration", lambda: complete_calibration(identity))
    source.frame.depth[:] = 0
    monkeypatch.setattr(service, "detect_occupancy", lambda *args: pytest.fail("no depth: do not run RGB fallback"))
    report = service._verify_scene({"slots": [{"location": 1, "expected_labware": None}]})
    assert not report["summary"]["pass"]
    assert report["slots"][0]["status"] == "unknown"


async def test_slot_without_depth_stays_unknown_despite_rgb_empty_result(selected, monkeypatch):
    source, _, _ = selected
    identity = service._camera_identity(service._get_camera(), source.frame)
    monkeypatch.setattr(service, "load_calibration", lambda: complete_calibration(identity))
    slot = SimpleNamespace(location=1, occupied=False, depth_delta_mm=None)
    detected = SimpleNamespace(slots=[slot], get_slot=lambda loc: slot)
    monkeypatch.setattr(service, "detect_occupancy", lambda *args: detected)
    report = service._verify_scene({"slots": [{"location": 1, "expected_labware": None}]})
    assert not report["summary"]["pass"]
    assert report["slots"][0]["status"] == "unknown"
    assert (await service.detect()).status_code == 503


def test_roi_tool_preserves_identity_only_for_the_bound_reference(selected, monkeypatch, tmp_path):
    from pybravo.vision import calibrate_rois

    source, _, _ = selected
    identity = service._camera_identity(service._get_camera(), source.frame)
    existing = complete_calibration(identity)
    existing.reference_image_path = str(tmp_path / "sensor-reference.png")
    monkeypatch.setattr(calibrate_rois, "load_calibration", lambda: existing)
    monkeypatch.setattr(calibrate_rois, "save_calibration", lambda cal: None)
    monkeypatch.setattr(calibrate_rois, "save_reference_image", lambda image: tmp_path / "other-reference.png")
    monkeypatch.setattr(calibrate_rois.cv2, "imread", lambda path: source.frame.color.copy())
    for name in ("namedWindow", "resizeWindow", "setMouseCallback", "imshow", "destroyAllWindows"):
        monkeypatch.setattr(calibrate_rois.cv2, name, lambda *a: None)
    monkeypatch.setattr(calibrate_rois.cv2, "waitKey", lambda *a: ord('q'))
    kept = calibrate_rois.run_calibration(existing.reference_image_path, locations=[1])
    assert kept.camera_identity == identity
    assert kept.reference_image_path == existing.reference_image_path
    unrelated = calibrate_rois.run_calibration(str(tmp_path / "some-other-image.png"), locations=[1])
    assert unrelated.camera_identity is None
