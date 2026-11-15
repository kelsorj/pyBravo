"""The vision service's deck check: reference pictures, and what it will and will not vouch for."""

import time

import numpy as np
import pytest
from fastapi import HTTPException

from pybravo.vision import baselines, camera_calibration, hub_api
from pybravo.vision.config import CameraConfig
from pybravo.vision.frames import Frame
from pybravo.vision.hub import CameraHub
from pybravo.vision.sources.base import CameraSource
from tests.fakes import render
from tests.test_vision_checks import ABOVE, ask, scene
from tests.test_vision_pose import HEIGHT, WIDTH, head_points, pad_corners


class ShownSource(CameraSource):
    """A camera that shows whatever picture the test last gave it."""

    kind = "synthetic"

    def __init__(self, config):
        super().__init__(config.id, name=config.name, roles=config.roles)
        self._number = 0

    def _pump(self):
        self._stop.wait()

    def show(self, image, age_s=0.0):
        self._number += 1
        now = time.time() - age_s
        self.ring.append(Frame(render.jpeg(image), self._number, now, now))


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_CAMERA_CALIBRATION_FILE", str(tmp_path / "calibration.yaml"))
    monkeypatch.setenv("PYBRAVO_VISION_REFERENCE_DIR", str(tmp_path / "reference"))
    hub = CameraHub([CameraConfig("top", "synthetic")], factory=ShownSource)
    hub.start()
    hub_api.set_hub(hub)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


def calibrate(camera_id="top", camera=ABOVE):
    world = np.vstack([pad_corners(), head_points()])
    request = {"width": WIDTH, "height": HEIGHT,
               "points": [{"world": list(map(float, w)), "pixel": list(map(float, p))}
                          for w, p in zip(world, camera.project(world), strict=True)]}
    solution, points = camera_calibration.solve_from_request(request)
    return camera_calibration.save(camera_id, solution, points)


def by_location(result):
    return {finding["location"]: finding for finding in result["findings"]}


async def test_nothing_is_vouched_for_until_the_camera_is_set_up_and_each_gap_is_named(hub):
    source = hub.get("top")
    source.show(render.render(ABOVE, scene()))
    request = {"locations": ask()}

    result = await hub_api.check_deck(request)
    assert {finding["verdict"] for finding in result["findings"]} == {"unknown"} and len(result["findings"]) == 9
    assert result["cameras"][0]["reason"] == "its position has not been solved"

    calibrate()
    result = await hub_api.check_deck(request)
    assert result["cameras"][0]["reason"] == "it has no picture of the empty deck"
    assert {finding["verdict"] for finding in result["findings"]} == {"unknown"}
    assert all(finding["reason"] == "no camera could check it" for finding in result["findings"])

    assert (await hub_api.camera_baseline_get("top"))["exists"] is False
    source.show(render.render(ABOVE, scene()))          # a picture taken after the position was solved
    kept = await hub_api.camera_baseline_capture("top")
    assert kept["exists"] is True and kept["width"] == WIDTH and kept["stale"] is False
    result = await hub_api.check_deck(request)
    assert result["cameras"][0]["usable"] is True
    assert {finding["verdict"] for finding in result["findings"]} == {"ok"}


async def test_the_deck_in_view_is_compared_with_the_deck_expected(hub):
    source = hub.get("top")
    calibrate()
    source.show(render.render(ABOVE, scene()))
    await hub_api.camera_baseline_capture("top")

    source.show(render.render(ABOVE, scene((2, 5)), noise=3.0, brightness=0.9))
    found = by_location(await hub_api.check_deck({"locations": ask(expected_occupied=(2, 9))}))
    assert found[2]["verdict"] == "ok" and found[2]["cameras"] == ["top"]
    assert found[5]["verdict"] == "mismatch" and found[5]["observed"] == "occupied"
    assert found[9]["verdict"] == "mismatch" and found[9]["observed"] == "empty"
    assert found[1]["verdict"] == "ok"


async def test_a_stopped_camera_or_an_outdated_reference_gives_unknown_not_a_pass(hub):
    source = hub.get("top")
    calibrate()
    source.show(render.render(ABOVE, scene()))
    await hub_api.camera_baseline_capture("top")

    # The camera stops. Its last picture shows an empty deck, which is what is expected.
    source.show(render.render(ABOVE, scene()), age_s=30.0)
    result = await hub_api.check_deck({"locations": ask()})
    assert {finding["verdict"] for finding in result["findings"]} == {"unknown"}
    assert "no recent picture" in result["cameras"][0]["reason"]

    # The camera is moved and its position solved again; the old reference no longer applies.
    source.show(render.render(ABOVE, scene()))
    time.sleep(0.01)
    calibrate()
    result = await hub_api.check_deck({"locations": ask()})
    assert {finding["verdict"] for finding in result["findings"]} == {"unknown"}
    assert "older than its solved position" in result["cameras"][0]["reason"]
    assert (await hub_api.camera_baseline_get("top"))["stale"] is True


async def test_a_reference_can_be_seen_replaced_and_removed(hub):
    source = hub.get("top")
    picture = render.render(ABOVE, scene())
    source.show(picture)
    await hub_api.camera_baseline_capture("top")
    image = await hub_api.camera_baseline_image("top")
    assert image.media_type == "image/jpeg" and image.body[:2] == b"\xff\xd8"
    assert (baselines.reference_dir() / "top" / "empty_deck.jpg").is_file()

    assert (await hub_api.camera_baseline_delete("top"))["removed"] is True
    assert (await hub_api.camera_baseline_get("top"))["exists"] is False
    with pytest.raises(HTTPException) as missing:
        await hub_api.camera_baseline_image("top")
    assert missing.value.status_code == 404
    assert (await hub_api.camera_baseline_delete("top"))["removed"] is False


async def test_a_reference_is_never_taken_from_a_stopped_camera_or_under_an_unsafe_name(hub):
    source = hub.get("top")
    with pytest.raises(HTTPException) as empty:
        await hub_api.camera_baseline_capture("top")
    assert empty.value.status_code == 503
    source.show(render.render(ABOVE, scene()), age_s=20.0)
    with pytest.raises(HTTPException) as stale:
        await hub_api.camera_baseline_capture("top")
    assert stale.value.status_code == 503 and "no recent picture" in stale.value.detail
    source.show(render.render(ABOVE, scene()))
    for name in ("../escape", "Empty Deck", ""):
        if not name:
            continue
        with pytest.raises(HTTPException) as refused:
            await hub_api.camera_baseline_capture("top", {"name": name})
        assert refused.value.status_code == 400
    with pytest.raises(HTTPException) as unknown:
        await hub_api.camera_baseline_get("nope")
    assert unknown.value.status_code == 404


async def test_with_no_camera_at_all_every_position_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_CAMERA_CALIBRATION_FILE", str(tmp_path / "calibration.yaml"))
    hub_api.set_hub(CameraHub([]))
    try:
        result = await hub_api.check_deck({"locations": ask(only=(1, 2))})
    finally:
        hub_api.set_hub(None)
    assert result["cameras"] == []
    assert [(finding["verdict"], finding["reason"]) for finding in result["findings"]] == [
        ("unknown", "no camera is set up")] * 2


# -- through the main server's routes ---------------------------------------------


class ServiceClient:
    """Stands in for the HTTP client: calls the vision service's own route functions."""

    base_url = "http://vision.test"

    def request_json(self, path, method="GET", payload=None, timeout=5.0):
        import asyncio

        if path == "/checks/deck":
            return asyncio.run(hub_api.check_deck(payload))
        camera_id = path.split("/")[2]
        call = {"GET": hub_api.camera_baseline_get, "DELETE": hub_api.camera_baseline_delete,
                "POST": hub_api.camera_baseline_capture}[method]
        return asyncio.run(call(camera_id, payload) if method == "POST" else call(camera_id))


async def test_the_main_server_asks_about_the_deck_model_as_it_stands(hub):
    from pybravo.web import vision_routes

    asked = []

    def deck_request():
        asked.append("deck model read")
        return {"locations": ask(expected_occupied=(9,)), "exclude_boxes": []}

    enabled = {"on": True}

    def require_enabled():
        if not enabled["on"]:
            raise HTTPException(status_code=404, detail="Vision feature is disabled in the active profile")

    router = vision_routes.build_camera_router(require_enabled=require_enabled, client=ServiceClient,
                                               deck_request=deck_request)
    routes = {(route.path, next(iter(route.methods))): route.endpoint for route in router.routes
              if getattr(route, "methods", None)}

    source = hub.get("top")
    calibrate()
    source.show(render.render(ABOVE, scene()))
    saved = await routes[("/api/vision/cameras/{camera_id}/baseline", "POST")]("top")
    assert saved["exists"] is True
    assert (await routes[("/api/vision/cameras/{camera_id}/baseline", "GET")]("top"))["stale"] is False

    found = by_location(await routes[("/api/vision/checks/deck", "POST")]())
    assert asked == ["deck model read"]
    assert found[9]["verdict"] == "mismatch" and found[9]["observed"] == "empty"      # model says a plate is there
    assert found[1]["verdict"] == "ok"

    assert (await routes[("/api/vision/cameras/{camera_id}/baseline", "DELETE")]("top"))["removed"] is True
    found = by_location(await routes[("/api/vision/checks/deck", "POST")]())
    assert {finding["verdict"] for finding in found.values()} == {"unknown"}

    enabled["on"] = False
    with pytest.raises(HTTPException) as off:
        await routes[("/api/vision/checks/deck", "POST")]()
    assert off.value.status_code == 404


async def test_a_camera_knocked_since_its_empty_deck_picture_takes_no_part(hub):
    source = hub.get("top")
    calibrate()
    source.show(render.render(ABOVE, scene()))
    await hub_api.camera_baseline_capture("top")
    source.show(render.render(ABOVE, scene(), shift=(24.0, 6.0)))              # same deck, camera pushed aside
    result = await hub_api.check_deck({"locations": ask()})
    assert {finding["verdict"] for finding in result["findings"]} == {"unknown"}
    assert "has moved since its picture of the empty deck" in result["cameras"][0]["reason"]
    # A little vibration is not a move: the same deck still passes.
    source.show(render.render(ABOVE, scene(), shift=(2.5, -1.5), noise=3.0))
    result = await hub_api.check_deck({"locations": ask()})
    assert {finding["verdict"] for finding in result["findings"]} == {"ok"}


async def test_the_observation_route_gives_a_planner_the_cameras_view_beside_the_model(hub):
    from pybravo.web import camera_checks, vision_routes

    router = vision_routes.build_camera_router(
        require_enabled=lambda: None, client=ServiceClient,
        deck_request=lambda: {"locations": ask(expected_occupied=(9,)), "exclude_boxes": []},
        observe=camera_checks.deck_observation)
    observe = next(route.endpoint for route in router.routes if route.path == "/api/vision/observation")

    # Before anything is set up: every position unknown, and the reason is given.
    hub.get("top").show(render.render(ABOVE, scene()))
    blind = await observe()
    assert blind["any_camera_took_part"] is False and blind["summary"]["unknown"] == 9
    assert blind["cameras"][0]["reason"] == "its position has not been solved"

    calibrate()
    hub.get("top").show(render.render(ABOVE, scene((2,))))
    await hub_api.camera_baseline_capture("top")                       # (a deck with a plate at 2 as "empty")
    hub.get("top").show(render.render(ABOVE, scene((2,)), noise=3.0))
    seen = await observe()
    assert seen["any_camera_took_part"] is True
    by_location = {position["location"]: position for position in seen["positions"]}
    assert by_location[9]["deck_model"] == "occupied" and by_location[9]["camera"] == "empty"
    assert by_location[9]["agrees"] is False and by_location[1]["agrees"] is True
    assert seen["caveats"]
