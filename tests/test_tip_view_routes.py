"""A camera's tip view: where it is kept, the vision service's routes, and the server's.

The pictures are drawn (``tests/test_tip_view.py``), so every test knows where
the tips really are.
"""

from __future__ import annotations

import asyncio
import time

import cv2
import numpy as np
import pytest
from fastapi import HTTPException

from pybravo.vision import camera_calibration, hub_api, tip_view, tip_view_store
from pybravo.vision.config import CameraConfig
from pybravo.vision.frames import Frame
from pybravo.vision.hub import CameraHub
from pybravo.vision.pose import PoseSolution
from pybravo.vision.sources import CameraError
from pybravo.web import vision_routes
from tests.fakes import render, tips
from tests.test_tip_view import COUNT, LARGER_TIPS, MODEL, PICTURE, PITCH_MM, ROW, camera, check_straight, picture
from tests.test_vision_deck_check_routes import ShownSource

ASK = {"count": COUNT, "pitch_mm": PITCH_MM}


class StillSource(ShownSource):
    """A camera that also takes a larger still, of whatever the test gives it."""

    largest_still = "uxga"
    larger = None
    asked: list[str | None] = []

    def still(self, **options):
        StillSource.asked.append(options.get("framesize"))
        if StillSource.larger is None:
            raise CameraError("the camera did not answer")
        now = time.time()
        return Frame(render.jpeg(StillSource.larger), 1, now, now)


def started(tmp_path, monkeypatch, factory):
    monkeypatch.setenv("PYBRAVO_TIP_VIEW_FILE", str(tmp_path / "tip_views.yaml"))
    monkeypatch.setenv("PYBRAVO_CAMERA_CALIBRATION_FILE", str(tmp_path / "calibration.yaml"))
    hub = CameraHub([CameraConfig("side", "synthetic")], factory=factory)
    hub.start()
    hub_api.set_hub(hub)
    return hub


@pytest.fixture
def hub(tmp_path, monkeypatch):
    hub = started(tmp_path, monkeypatch, ShownSource)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


@pytest.fixture
def still_hub(tmp_path, monkeypatch):
    StillSource.larger, StillSource.asked = None, []
    hub = started(tmp_path, monkeypatch, StillSource)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


def decoded(response):
    return cv2.imdecode(np.frombuffer(response.body, np.uint8), cv2.IMREAD_COLOR)


# -- where it is kept -------------------------------------------------------------------


def test_a_tip_view_is_kept_in_its_own_untracked_file_and_read_back(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_TIP_VIEW_FILE", str(tmp_path / "kept" / "tip_views.yaml"))
    assert tip_view_store.load("side") is None and tip_view_store.delete("side") is False
    view = tip_view.tip_view(PICTURE, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    record = tip_view_store.save("side", view, PITCH_MM, "the live picture")
    assert record["count"] == COUNT and record["pitch_mm"] == PITCH_MM and record["saved_at"] <= time.time()
    assert record["tip_id"] == tip_view_store.ANY_TIPS                 # the kind of tip was not said
    again = tip_view_store.view_of(tip_view_store.load("side"))
    assert np.allclose(again.matrix, view.matrix) and again.end_row == pytest.approx(view.end_row)
    assert "Not tracked in git" in (tmp_path / "kept" / "tip_views.yaml").read_text(encoding="utf-8")
    assert tip_view_store.delete("side") is True and tip_view_store.load("side") is None
    # A file that cannot be read, or a record with no view in it, is no tip view rather than an error.
    (tmp_path / "kept" / "tip_views.yaml").write_text("cameras: [not, a, mapping", encoding="utf-8")
    assert tip_view_store.load_all() == {}
    assert tip_view_store.view_of({"view": {"matrix": "nonsense"}}) is None and tip_view_store.view_of(None) is None


def test_each_kind_of_tip_has_a_view_of_its_own(tmp_path, monkeypatch):
    """A longer tip ends somewhere else in the picture, so one camera keeps a view for each kind it has been shown."""
    monkeypatch.setenv("PYBRAVO_TIP_VIEW_FILE", str(tmp_path / "tip_views.yaml"))
    short = tip_view.tip_view(PICTURE, COUNT, PITCH_MM, focal_px=MODEL.focal_px)
    long_row = tips.tip_row(first=ROW["first"], count=COUNT, pitch_mm=PITCH_MM, **LARGER_TIPS["30 uL"])
    model = camera(up=24.0, away=78.0)
    longer = tip_view.tip_view(picture(model, row=long_row), COUNT, PITCH_MM, focal_px=model.focal_px)
    tip_view_store.save("side", short, PITCH_MM, "the live picture", "st_10ul")
    tip_view_store.save("side", longer, PITCH_MM, "the live picture", "st_30ul")
    tip_view_store.save("front", short, PITCH_MM, "the live picture")
    assert tip_view_store.saved_for("side") == ["st_30ul", "st_10ul"]         # the newest first
    assert tip_view_store.saved_for("front") == ["any"] and tip_view_store.saved_for("nowhere") == []
    assert tip_view_store.view_of(tip_view_store.load("side", "st_10ul")).end_row == pytest.approx(short.end_row)
    assert tip_view_store.view_of(tip_view_store.load("side", "st_30ul")).end_row == pytest.approx(longer.end_row)
    assert tip_view_store.load("side") is None and tip_view_store.load("side", "st_70ul") is None
    # Forgetting one kind leaves the others, and forgetting the last leaves no entry for the camera.
    assert tip_view_store.delete("side", "st_10ul") is True and tip_view_store.delete("side", "st_10ul") is False
    assert tip_view_store.saved_for("side") == ["st_30ul"]
    assert tip_view_store.delete("front") is True and "front" not in tip_view_store.load_all()
    for name in ("../elsewhere", "a tip", "x" * 65, "-leading"):
        with pytest.raises(ValueError, match="tip id"):
            tip_view_store.tip_name(name)
    assert tip_view_store.tip_name(None) == tip_view_store.tip_name("  ") == "any"
    assert tip_view_store.tip_name(" st_10ul ") == "st_10ul"


def test_the_default_file_is_a_local_one_that_git_ignores(monkeypatch):
    monkeypatch.delenv("PYBRAVO_TIP_VIEW_FILE", raising=False)
    path = tip_view_store.tip_view_file()
    assert path.name == "tip_views.local.yaml" and path.parent.name == "config"


# -- the vision service -------------------------------------------------------------------


async def test_the_tips_are_found_in_the_cameras_picture_kept_and_used_to_straighten_it(hub):
    hub.get("side").show(PICTURE)
    assert await hub_api.camera_tip_view_get("side") == {"camera": "side", "tip_id": "any", "tip_view": None, "saved_for": []}
    with pytest.raises(HTTPException) as nothing_yet:
        await hub_api.camera_tip_view_frame("side")
    assert nothing_yet.value.status_code == 404

    result = await hub_api.camera_tip_view_find("side", dict(ASK))
    assert result["found"] is True and result["saved"] is True and result["problem"] == ""
    assert result["tip_view"]["found_in"] == "the live picture" and result["tip_view"]["count"] == COUNT
    view = tip_view.TipView.from_dict(result["tip_view"]["view"])
    check_straight(view, MODEL, scale=0.25)                           # the camera's angle of view was not known...
    assert any("angle of view is not known" in message for message in result["messages"])   # ...and it says so
    assert (await hub_api.camera_tip_view_get("side"))["tip_view"]["view"] == result["tip_view"]["view"]

    plain = await hub_api.camera_tip_view_frame("side")
    assert plain.media_type == "image/jpeg" and plain.headers["cache-control"] == "no-store"
    straight = decoded(plain)
    assert straight.shape[:2] == (view.height, view.width)
    # In it the tips end on the row the view says, every one.
    assert tip_view.ends_off_row(PICTURE, view) < 0.1
    seen = tip_view.ends_seen(straight, view)
    assert np.isfinite(seen).all() and np.abs(seen - view.end_row).max() < 0.15 * view.px_per_mm
    lined = decoded(await hub_api.camera_tip_view_frame("side", lines=True))
    row = int(round(view.end_row))
    assert lined[row, 5, 1] > 150 > straight[row, 5, 1]              # a green line where the ends are

    removed = await hub_api.camera_tip_view_delete("side")
    assert removed["removed"] is True and (await hub_api.camera_tip_view_get("side"))["tip_view"] is None
    assert (await hub_api.camera_tip_view_delete("side"))["removed"] is False


async def test_the_vision_service_keeps_and_shows_a_view_for_each_kind_of_tip(hub):
    hub.get("side").show(PICTURE)
    first = await hub_api.camera_tip_view_find("side", {**ASK, "tip_id": "st_10ul"})
    assert first["found"] is True and first["tip_id"] == "st_10ul" and first["saved_for"] == ["st_10ul"]
    assert first["tip_view"]["tip_id"] == "st_10ul"
    # Longer tips go on, the head is held higher, and the camera is shown them: a second view, beside the first.
    long_row = tips.tip_row(first=ROW["first"], count=COUNT, pitch_mm=PITCH_MM, **LARGER_TIPS["70 uL"])
    model = camera(up=24.0, away=78.0)
    hub.get("side").show(picture(model, row=long_row))
    second = await hub_api.camera_tip_view_find("side", {**ASK, "tip_id": "st_70ul"})
    assert second["found"] is True and second["saved_for"] == ["st_70ul", "st_10ul"]
    longer = tip_view.TipView.from_dict(second["tip_view"]["view"])
    check_straight(longer, model, row=long_row, scale=0.25)
    kept = await hub_api.camera_tip_view_get("side", tip_id="st_10ul")
    assert kept["tip_view"]["view"] == first["tip_view"]["view"] and kept["saved_for"] == ["st_70ul", "st_10ul"]
    assert (await hub_api.camera_tip_view_get("side"))["tip_view"] is None            # none for tips of no stated kind
    assert decoded(await hub_api.camera_tip_view_frame("side", tip_id="st_70ul")).shape[:2] == (longer.height, longer.width)
    with pytest.raises(HTTPException) as none_for_these:
        await hub_api.camera_tip_view_frame("side", tip_id="st_30ul")
    assert none_for_these.value.status_code == 404
    # Not finding the long tips again leaves both views as they were.
    hub.get("side").show(picture(MODEL, with_tips=False))
    missed = await hub_api.camera_tip_view_find("side", {**ASK, "tip_id": "st_70ul"})
    assert missed["found"] is False and missed["tip_view"]["view"] == second["tip_view"]["view"]
    forgotten = await hub_api.camera_tip_view_delete("side", tip_id="st_70ul")
    assert forgotten["removed"] is True and forgotten["saved_for"] == ["st_10ul"] and forgotten["tip_view"] is None
    for call in (hub_api.camera_tip_view_get("side", tip_id="../x"), hub_api.camera_tip_view_delete("side", tip_id="a b"),
                 hub_api.camera_tip_view_frame("side", tip_id="a/b"), hub_api.camera_tip_view_find("side", {**ASK, "tip_id": "a b"})):
        with pytest.raises(HTTPException) as bad_name:
            await call
        assert bad_name.value.status_code == 400


async def test_finding_without_saving_keeps_nothing(hub):
    hub.get("side").show(PICTURE)
    result = await hub_api.camera_tip_view_find("side", {**ASK, "save": False})
    assert result["found"] is True and result["saved"] is False and "view" in result["tip_view"]
    assert tip_view_store.load("side") is None


async def test_a_picture_with_no_such_row_of_tips_changes_nothing_and_says_why(hub):
    hub.get("side").show(PICTURE)
    kept = (await hub_api.camera_tip_view_find("side", dict(ASK)))["tip_view"]
    hub.get("side").show(picture(MODEL, with_tips=False))
    result = await hub_api.camera_tip_view_find("side", dict(ASK))
    assert result["found"] is False and result["saved"] is False and "tips" in result["problem"]
    assert result["tip_view"] == kept == tip_view_store.load("side")        # what was saved before is still there
    assert result["saved_for"] == ["any"]


async def test_the_solved_camera_supplies_its_own_angle_of_view(hub):
    hub.get("side").show(PICTURE)
    camera_calibration.save("side", PoseSolution(model=MODEL, rms_px=0.5, max_px=1.0, residuals_px=[]), [])
    assert hub_api._focal_for("side", MODEL.width) == pytest.approx(MODEL.focal_px)
    assert hub_api._focal_for("side", 2 * MODEL.width) == pytest.approx(2 * MODEL.focal_px)   # for a larger picture of it
    assert hub_api._focal_for("unsolved", 800) is None
    result = await hub_api.camera_tip_view_find("side", dict(ASK))
    assert not any("angle of view is not known" in message for message in result["messages"])
    check_straight(tip_view.TipView.from_dict(result["tip_view"]["view"]), MODEL)


async def test_what_is_asked_for_has_to_make_sense(hub):
    hub.get("side").show(PICTURE)
    for request in ({}, {"count": 2, "pitch_mm": 4.5}, {"count": 16}, {"count": 16, "pitch_mm": 0.2},
                    {"count": "many", "pitch_mm": 4.5}, {"count": 400, "pitch_mm": 4.5}):
        with pytest.raises(HTTPException) as refused:
            await hub_api.camera_tip_view_find("side", request)
        assert refused.value.status_code == 400
    with pytest.raises(HTTPException) as unknown:
        await hub_api.camera_tip_view_get("nowhere")
    assert unknown.value.status_code == 404


async def test_a_stopped_camera_or_a_picture_of_another_shape_is_not_straightened(hub):
    hub.get("side").show(PICTURE)
    await hub_api.camera_tip_view_find("side", dict(ASK))
    hub.get("side").show(np.zeros((500, 800, 3), np.uint8))           # the camera now sends another shape of picture
    with pytest.raises(HTTPException) as wrong_shape:
        await hub_api.camera_tip_view_frame("side")
    assert wrong_shape.value.status_code == 409 and "Find the tips again" in wrong_shape.value.detail
    hub.get("side").show(PICTURE, age_s=30.0)                          # and now none for half a minute
    for call in (hub_api.camera_tip_view_frame("side"), hub_api.camera_tip_view_find("side", dict(ASK))):
        with pytest.raises(HTTPException) as stale:
            await call
        assert stale.value.status_code == 503


async def test_a_camera_that_takes_a_larger_still_has_its_tips_found_there(still_hub):
    large_model = camera(width=1600, focal=940.0)
    StillSource.larger = picture(large_model)
    still_hub.get("side").show(PICTURE)
    result = await hub_api.camera_tip_view_find("side", dict(ASK))
    assert StillSource.asked == ["uxga"] and result["tip_view"]["found_in"] == "the camera's larger still"
    view = tip_view.TipView.from_dict(result["tip_view"]["view"])
    assert (view.source_width, view.source_height) == (1600, 1200)
    check_straight(view, large_model, scale=0.25)
    # The live picture, half the size, is straightened by the same view into the same finer picture.
    straight = decoded(await hub_api.camera_tip_view_frame("side"))
    assert straight.shape[:2] == (view.height, view.width)
    assert tip_view.ends_off_row(PICTURE, view) < 0.15

    # Asked not to, it leaves the camera's stream alone.
    StillSource.asked = []
    result = await hub_api.camera_tip_view_find("side", {**ASK, "larger_picture": False})
    assert StillSource.asked == [] and result["tip_view"]["found_in"] == "the live picture"


async def test_a_larger_still_that_fails_or_shows_another_view_is_not_used(still_hub):
    still_hub.get("side").show(PICTURE)
    result = await hub_api.camera_tip_view_find("side", dict(ASK))            # the still cannot be taken
    assert result["found"] is True and result["tip_view"]["found_in"] == "the live picture"
    assert any("larger picture could not be taken" in message for message in result["messages"])

    StillSource.larger = picture(camera(width=1600, focal=940.0, up=26.0))     # a still from somewhere else
    result = await hub_api.camera_tip_view_find("side", dict(ASK))
    assert result["found"] is True and result["tip_view"]["found_in"] == "the live picture"
    assert any("does not line up" in message for message in result["messages"])
    check_straight(tip_view.TipView.from_dict(result["tip_view"]["view"]), MODEL, scale=0.25)


# -- the server ---------------------------------------------------------------------------


class ServiceClient:
    """Stands in for the HTTP client: records what the server asked the vision service for."""

    base_url = "http://vision.test"
    asked: list[tuple] = []

    def request_json(self, path, method="GET", payload=None, timeout=5.0):
        ServiceClient.asked.append((method, path, payload))
        return {"camera": "side", "tip_view": None}

    def request_raw(self, path, method="GET", payload=None, timeout=5.0):
        ServiceClient.asked.append((method, path, payload))
        return b"\xff\xd8 picture \xff\xd9", "image/jpeg", {"X-Captured-At": "12.5", "Server": "private"}


def server_route(path, method, require_enabled=lambda: None):
    router = vision_routes.build_camera_router(require_enabled=require_enabled, client=ServiceClient)
    return next(item.endpoint for item in router.routes if item.path == path and method in item.methods)


async def test_the_server_passes_each_tip_view_call_to_the_vision_service():
    ServiceClient.asked = []
    base = "/api/vision/cameras/{camera_id}/tip-view"
    assert await server_route(base, "GET")("side") == {"camera": "side", "tip_view": None}
    await server_route(base, "POST")("side", {**ASK, "save": False, "tip_id": "st_30ul"})
    await server_route(base, "DELETE")("side")
    frame = await server_route(base + "/frame", "GET")("side", lines=True)
    # And for one kind of tip, named in the address.
    await server_route(base, "GET")("side", tip_id="st_30ul")
    await server_route(base, "DELETE")("side", tip_id="st_30ul")
    await server_route(base + "/frame", "GET")("side", lines=False, tip_id="st 30&ul")
    assert ServiceClient.asked == [("GET", "/cameras/side/tip-view", None),
                                   ("POST", "/cameras/side/tip-view", {**ASK, "save": False, "tip_id": "st_30ul"}),
                                   ("DELETE", "/cameras/side/tip-view", None),
                                   ("GET", "/cameras/side/tip-view/frame?lines=true", None),
                                   ("GET", "/cameras/side/tip-view?tip_id=st_30ul", None),
                                   ("DELETE", "/cameras/side/tip-view?tip_id=st_30ul", None),
                                   ("GET", "/cameras/side/tip-view/frame?tip_id=st+30%26ul&lines=false", None)]
    assert frame.media_type == "image/jpeg" and frame.headers["x-captured-at"] == "12.5"
    assert "server" not in frame.headers and frame.headers["cache-control"] == "no-store"


async def test_the_server_refuses_tip_view_calls_when_vision_is_off():
    def off():
        raise HTTPException(status_code=404, detail="Vision feature is disabled in the active profile")

    for path, method, arguments in (("/api/vision/cameras/{camera_id}/tip-view", "GET", ("side",)),
                                    ("/api/vision/cameras/{camera_id}/tip-view", "POST", ("side", dict(ASK))),
                                    ("/api/vision/cameras/{camera_id}/tip-view/frame", "GET", ("side",))):
        with pytest.raises(HTTPException) as refused:
            await server_route(path, method, require_enabled=off)(*arguments)
        assert refused.value.status_code == 404


def test_these_tests_do_not_leave_an_event_loop_policy_behind():
    """The route functions are plain coroutines; calling one outside a test's loop works too."""
    assert asyncio.run(server_route("/api/vision/cameras/{camera_id}/tip-view", "GET")("side")) == {"camera": "side",
                                                                                                "tip_view": None}
