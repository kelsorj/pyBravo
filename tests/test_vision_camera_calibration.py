"""Saving a camera's solved position, and the routes that solve and keep it."""

import numpy as np
import pytest
from fastapi import HTTPException

from pybravo.vision import camera_calibration, hub_api
from pybravo.vision.config import CameraConfig
from pybravo.vision.hub import CameraHub
from pybravo.vision.pose import PoseError
from pybravo.vision.sources.base import CameraSource
from tests.test_vision_pose import HEIGHT, SIDE, WIDTH, head_points, pad_corners


class IdleSource(CameraSource):
    kind = "synthetic"

    def __init__(self, config):
        super().__init__(config.id, name=config.name, roles=config.roles)

    def _pump(self):
        self._stop.wait()


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_CAMERA_CALIBRATION_FILE", str(tmp_path / "calibration.yaml"))
    hub = CameraHub([CameraConfig("side", "synthetic")], factory=IdleSource)
    hub_api.set_hub(hub)
    yield hub
    hub_api.set_hub(None)


def _request(camera=SIDE, shift=None):
    world = np.vstack([pad_corners(), head_points()])
    pixels = camera.project(world)
    if shift:
        index, offset = shift
        pixels[index] += offset
    return {
        "width": WIDTH, "height": HEIGHT,
        "points": [{"label": f"Point {number}", "world": list(map(float, position)), "pixel": list(map(float, pixel))}
                   for number, (position, pixel) in enumerate(zip(world, pixels, strict=True), 1)],
    }


async def test_solving_shows_the_fit_and_changes_nothing(hub):
    assert (await hub_api.camera_calibration_get("side")) == {"camera": "side", "calibrated": False,
                                                               "calibration": None}
    solved = (await hub_api.camera_calibration_solve("side", _request()))["calibration"]
    assert solved["quality"] == "good" and solved["rms_px"] < 0.5 and len(solved["points"]) == 39
    assert solved["model"]["position_mm"] == pytest.approx(list(SIDE.position), abs=1.0)
    assert all(point["error_px"] < 0.5 for point in solved["points"])
    assert (await hub_api.camera_calibration_get("side"))["calibrated"] is False
    assert not camera_calibration.calibration_file().exists()


async def test_saving_keeps_it_across_a_restart_and_deleting_forgets_it(hub):
    saved = await hub_api.camera_calibration_save("side", _request())
    assert saved["calibrated"] is True and saved["calibration"]["saved_at"] > 0
    text = camera_calibration.calibration_file().read_text()
    assert text.startswith("# Solved camera positions") and "Not tracked in git" in text
    # A new process reads the same file.
    loaded = (await hub_api.camera_calibration_get("side"))["calibration"]
    assert loaded["model"]["matrix"] == saved["calibration"]["model"]["matrix"]
    assert loaded["points"][0] == saved["calibration"]["points"][0]

    assert (await hub_api.camera_calibration_delete("side"))["removed"] is True
    assert (await hub_api.camera_calibration_get("side"))["calibrated"] is False
    assert (await hub_api.camera_calibration_delete("side"))["removed"] is False


async def test_the_server_solves_from_the_points_and_ignores_any_model_sent_to_it(hub):
    request = {**_request(), "model": {"matrix": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]]},
               "rms_px": 0.0, "quality": "good"}
    saved = (await hub_api.camera_calibration_save("side", request))["calibration"]
    assert saved["model"]["position_mm"] == pytest.approx(list(SIDE.position), abs=1.0)


async def test_a_fit_too_poor_to_be_a_calibration_is_shown_but_not_saved(hub):
    world = np.vstack([pad_corners(), head_points()])
    pixels = SIDE.project(world)[::-1]
    request = {"width": WIDTH, "height": HEIGHT,
               "points": [{"world": list(map(float, w)), "pixel": list(map(float, p))}
                          for w, p in zip(world, pixels, strict=True)]}
    try:
        solved = (await hub_api.camera_calibration_solve("side", request))["calibration"]
    except HTTPException as refused:
        assert refused.status_code == 400
    else:
        assert solved["quality"] == "poor"
    with pytest.raises(HTTPException) as refused:
        await hub_api.camera_calibration_save("side", request)
    assert refused.value.status_code == 400
    assert not camera_calibration.calibration_file().exists()


async def test_one_misplaced_point_is_reported_against_that_point(hub):
    solved = (await hub_api.camera_calibration_solve("side", _request(shift=(4, (70.0, 50.0)))))["calibration"]
    worst = max(solved["points"], key=lambda point: point["error_px"])
    assert worst["label"] == "Point 5"


async def test_bad_requests_and_unknown_cameras_are_refused_with_the_reason(hub):
    for body, reason in (
        ({}, "No points"),
        ({"points": [], "width": WIDTH, "height": HEIGHT}, "No points"),
        ({"points": [{"world": [1, 2, 3]}] * 4, "width": WIDTH, "height": HEIGHT}, "Point 1 needs"),
        ({"points": [{"world": [1, 2], "pixel": [3, 4]}] * 4, "width": WIDTH, "height": HEIGHT}, "three machine"),
        ({**_request(), "width": "wide"}, "picture size"),
        ({**_request(), "points": _request()["points"][:3]}, "At least 4"),
    ):
        with pytest.raises(HTTPException) as refused:
            await hub_api.camera_calibration_solve("side", body)
        assert refused.value.status_code == 400 and reason in refused.value.detail, body
    for call in (hub_api.camera_calibration_get("nope"), hub_api.camera_calibration_solve("nope", _request()),
                 hub_api.camera_calibration_save("nope", _request()), hub_api.camera_calibration_delete("nope")):
        with pytest.raises(HTTPException) as missing:
            await call
        assert missing.value.status_code == 404


def test_each_camera_has_its_own_entry_and_a_damaged_file_reads_as_no_calibration(hub):
    solution, points = camera_calibration.solve_from_request(_request())
    camera_calibration.save("side", solution, points)
    camera_calibration.save("top", solution, points)
    assert set(camera_calibration.load_all()) == {"side", "top"}
    camera_calibration.delete("side")
    assert set(camera_calibration.load_all()) == {"top"}
    camera_calibration.calibration_file().write_text("cameras: [this is not\n")
    assert camera_calibration.load_all() == {} and camera_calibration.load("top") is None
    with pytest.raises(PoseError, match="At most"):
        camera_calibration.parse_points([{"world": [0, 0, 0], "pixel": [0, 0]}] * (camera_calibration.MAX_POINTS + 1))
    # Room for a full set of deck cards: nine cards of seven markers of four corners each.
    assert camera_calibration.MAX_POINTS >= 9 * 7 * 4 + 20
