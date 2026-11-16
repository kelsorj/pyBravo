"""Placing a camera from the deck cards: where a card lies, the vision service's route, the server's route."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException

from pybravo.bravo import Bravo
from pybravo.types import Axis
from pybravo.vision import deck_cards, hub_api
from pybravo.vision.config import CameraConfig
from pybravo.vision.frames import Frame
from pybravo.vision.hub import CameraHub
from pybravo.vision.sources import CameraError
from pybravo.web import vision_routes, vision_scene
from tests.fakes import cards, render
from tests.test_card_reader import ALL_NINE, CAMERA, CHECK, LARGE, ORIGINS, PADS, SMALL, finish, picture, view
from tests.test_vision_deck_check_routes import ShownSource
from tests.test_vision_pose import camera_at

PLACES = {str(position): origin for position, origin in ORIGINS.items()}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_CAMERA_CALIBRATION_FILE", str(tmp_path / "calibration.yaml"))
    hub = CameraHub([CameraConfig("top", "synthetic")], factory=ShownSource)
    hub.start()
    hub_api.set_hub(hub)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


# -- where a card lies ---------------------------------------------------------------


def taught(bravo, location):
    return tuple(float(bravo._teachpoints.get_teachpoint(location, axis)) for axis in (Axis.X, Axis.Y, Axis.Z))


def test_a_card_lies_where_a_plate_does_in_the_middle_of_its_pad():
    bravo = Bravo(mode="simulation")
    placed = vision_scene.card_origins(bravo)
    assert placed["frame"] == vision_scene.FRAME and placed["card_thickness_mm"] == 0.0 and placed["raised_mm"] == {}
    assert sorted(placed["cards"]) == [str(position) for position in deck_cards.POSITIONS]
    pads = {box["location"]: box for box in vision_scene.expected_scene(bravo)["boxes"] if box["kind"] == "pad"}
    for location in deck_cards.POSITIONS:
        tx, ty, tz = taught(bravo, location)
        corner = placed["cards"][str(location)]
        # A taught location is the A1 position of a 96-well plate, whatever the head: the card's corner
        # is a 96-well plate's margin back and to the left of it, and its face is the pad top.
        assert corner == pytest.approx([tx - 14.38, ty - 11.24, -tz])
        pad = pads[location]
        assert corner[0] + deck_cards.CARD_WIDTH_MM / 2 == pytest.approx((pad["lower_mm"][0] + pad["upper_mm"][0]) / 2, abs=0.02)
        assert corner[1] + deck_cards.CARD_HEIGHT_MM / 2 == pytest.approx((pad["lower_mm"][1] + pad["upper_mm"][1]) / 2, abs=0.02)
        assert corner[2] == pytest.approx(pad["upper_mm"][2])


def test_a_card_lies_exactly_where_the_scene_draws_a_plate_of_any_format():
    """The cards and the outlines drawn over a picture must agree, or a camera placed from one misdraws the other."""
    from pybravo.deck.geometry import well_geometry_from_metadata

    for wells in (96, 384, 1536):
        geometry = well_geometry_from_metadata({"wells": wells})
        plate = SimpleNamespace(length=deck_cards.CARD_WIDTH_MM, width=deck_cards.CARD_HEIGHT_MM, height=14.4,
                                metadata={"wells": wells, "offset_x_mm": geometry.offset_x_mm,
                                          "offset_y_mm": geometry.offset_y_mm})
        lower, _ = vision_scene._labware_box(plate, 100.0, 200.0, -140.0)
        assert lower == pytest.approx([100.0 - 14.38, 200.0 - 11.24, -140.0]), wells
        # And that format's A1 well is where its card's ring is printed.
        ax, ay = deck_cards.A1_OFFSETS_MM[str(wells)]
        assert [lower[0] + ax, lower[1] + ay] == pytest.approx([100.0 - geometry.offset_x_mm, 200.0 - geometry.offset_y_mm])


def test_a_cards_thickness_and_anything_it_stands_on_lift_its_face():
    bravo = Bravo(mode="simulation")
    flat = vision_scene.card_origins(bravo)["cards"]
    lifted = vision_scene.card_origins(bravo, thickness_mm=3.0, raised_mm={"5": 14.4, 9: 0})
    assert lifted["card_thickness_mm"] == 3.0 and lifted["raised_mm"] == {"5": 14.4, "9": 0.0}
    for position, corner in lifted["cards"].items():
        assert corner[:2] == flat[position][:2]
        assert corner[2] == pytest.approx(flat[position][2] + 3.0 + (14.4 if position == "5" else 0.0))


@pytest.mark.parametrize("options", [
    {"thickness_mm": -1}, {"thickness_mm": 50}, {"thickness_mm": "thick"},
    {"thickness_mm": float("nan")}, {"raised_mm": {"12": 5}}, {"raised_mm": {"5": 500}}, {"raised_mm": {"5": -2}},
    {"raised_mm": {"five": 5}}, {"raised_mm": {"5": "high"}},
])
def test_an_option_that_cannot_be_right_is_refused(options):
    with pytest.raises(ValueError):
        vision_scene.card_origins(Bravo(mode="simulation"), **options)


def test_a_position_with_no_taught_location_has_no_place_for_a_card():
    def get_teachpoint(location, axis):
        if location == 4:
            raise KeyError(location)
        return {Axis.X: 10.0 * location, Axis.Y: 20.0, Axis.Z: 140.0}[axis]

    bravo = SimpleNamespace(_teachpoints=SimpleNamespace(get_teachpoint=get_teachpoint),
                            profile=SimpleNamespace(head=SimpleNamespace()))
    placed = vision_scene.card_origins(bravo)
    assert "4" not in placed["cards"] and len(placed["cards"]) == 8
    assert placed["cards"]["1"] == pytest.approx([10.0 - 14.38, 20.0 - 11.24, -140.0])


# -- the vision service ----------------------------------------------------------------


def as_request(result):
    return {"width": result["width"], "height": result["height"],
            "points": [{"label": point["label"], "world": point["world"], "pixel": point["pixel"]}
                       for point in result["points"]]}


async def test_the_service_reads_the_cards_in_its_picture_and_saves_nothing(hub):
    hub.get("top").show(ALL_NINE)
    result = await hub_api.camera_calibration_from_cards("top", {"cards": PLACES})
    assert (result["camera"], result["width"], result["height"]) == ("top", CAMERA.width, CAMERA.height)
    assert result["mirrored_picture"] is False and len(result["markers"]) >= 50 and result["problem"] == ""
    assert [card["position"] for card in result["cards"] if card["used"]] == list(deck_cards.POSITIONS)
    fit = result["calibration"]
    assert fit["quality"] == "good" and len(fit["points"]) == len(result["points"])
    assert result["steadiness"]["deck_px"] < 1.0
    fitted = np.asarray(fit["model"]["matrix"]) @ np.c_[CHECK, np.ones(len(CHECK))].T
    assert np.linalg.norm((fitted[:2] / fitted[2]).T - CAMERA.project(CHECK), axis=1).max() < 1.5
    assert (await hub_api.camera_calibration_get("top"))["calibrated"] is False


async def test_the_points_it_returns_save_as_they_are_and_give_the_same_camera(hub):
    hub.get("top").show(ALL_NINE)
    result = await hub_api.camera_calibration_from_cards("top", {"cards": PLACES})
    assert len(result["points"]) > 200                                 # more than a hand ever marks
    saved = await hub_api.camera_calibration_save("top", as_request(result))
    assert saved["calibrated"] is True
    assert np.asarray(saved["calibration"]["model"]["matrix"]) == pytest.approx(
        np.asarray(result["calibration"]["model"]["matrix"]), rel=1e-6, abs=1e-6)
    assert (await hub_api.camera_calibration_get("top"))["calibration"]["quality"] == "good"


async def test_the_picture_a_person_is_looking_at_is_the_one_read(hub):
    source = hub.get("top")
    source.show(ALL_NINE, age_s=30.0)
    taken_at = source.ring.latest().captured_at
    # With no moment given the newest picture must be recent: a stopped camera is not read.
    with pytest.raises(HTTPException) as stale:
        await hub_api.camera_calibration_from_cards("top", {"cards": PLACES})
    assert stale.value.status_code == 503
    # Given the moment the page's picture was taken, that picture is read however old it now is.
    result = await hub_api.camera_calibration_from_cards("top", {"cards": PLACES, "at": taken_at})
    assert result["captured_at"] == taken_at and result["calibration"]["quality"] == "good"
    # A moment the buffer no longer holds is refused, not answered from some other picture.
    with pytest.raises(HTTPException) as gone:
        await hub_api.camera_calibration_from_cards("top", {"cards": PLACES, "at": time.time()})
    assert gone.value.status_code == 503 and "take it again" in gone.value.detail
    with pytest.raises(HTTPException) as nonsense:
        await hub_api.camera_calibration_from_cards("top", {"cards": PLACES, "at": "yesterday"})
    assert nonsense.value.status_code == 400


async def test_a_fit_that_could_be_out_by_any_amount_still_makes_an_answer_that_can_be_sent(hub, monkeypatch):
    import json
    import math

    from pybravo.vision import card_reader

    monkeypatch.setattr(card_reader, "could_be_out_px", lambda *args, **kwargs: math.inf)
    hub.get("top").show(ALL_NINE)
    result = await hub_api.camera_calibration_from_cards("top", {"cards": PLACES})
    assert result["steadiness"] == {"deck_px": None, "above_px": None, "above_mm": 60.0}
    assert any("could be about many pixels out" in message for message in result["messages"])
    json.dumps(result, allow_nan=False)                                # what the web framework will do with it


async def test_a_picture_with_no_cards_gives_no_camera_and_says_so(hub):
    hub.get("top").show(finish(render.render(CAMERA, PADS)))
    result = await hub_api.camera_calibration_from_cards("top", {"cards": PLACES})
    assert result["calibration"] is None and result["points"] == [] and result["markers"] == []
    assert result["problem"] == "No card was read in the picture." and result["steadiness"] is None


@pytest.mark.parametrize("given", [None, {}, [1, 2, 3], {"1": [1.0, 2.0]}, {"1": ["a", "b", "c"]},
                                   {"12": [1.0, 2.0, 3.0]}, {"1": [1.0, 2.0, float("inf")]}, {"one": [1.0, 2.0, 3.0]}])
async def test_the_service_refuses_card_places_it_cannot_use(hub, given):
    hub.get("top").show(ALL_NINE)
    with pytest.raises(HTTPException) as refused:
        await hub_api.camera_calibration_from_cards("top", {"cards": given})
    assert refused.value.status_code == 400


async def test_an_unknown_camera_is_not_found(hub):
    with pytest.raises(HTTPException) as missing:
        await hub_api.camera_calibration_from_cards("nowhere", {"cards": PLACES})
    assert missing.value.status_code == 404


# -- a camera with a larger still ---------------------------------------------------------


class StillSource(ShownSource):
    """A camera whose still is a larger picture than its live one, as a network camera's is."""

    largest_still = "full"
    large = None
    fail = False

    def __init__(self, config):
        super().__init__(config)
        self.asked = []

    def still(self, **options):
        self.asked.append(options)
        if self.fail:
            raise CameraError("the camera is busy")
        now = time.time()
        return Frame(render.jpeg(self.large), 1, now, now)


@pytest.fixture
def still_hub(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_CAMERA_CALIBRATION_FILE", str(tmp_path / "calibration.yaml"))
    hub = CameraHub([CameraConfig("side", "synthetic")], factory=StillSource)
    hub.start()
    hub_api.set_hub(hub)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


async def test_the_service_reads_the_cameras_larger_still_as_well_and_answers_in_the_live_pictures_pixels(still_hub):
    source = still_hub.get("side")
    source.show(picture(SMALL))
    source.large = picture(LARGE)
    alone = await hub_api.camera_calibration_from_cards("side", {"cards": PLACES, "larger_picture": False})
    assert source.asked == [] and not any("larger picture" in message for message in alone["messages"])

    both = await hub_api.camera_calibration_from_cards("side", {"cards": PLACES})
    assert source.asked == [{"framesize": "full"}]
    assert len(both["markers"]) >= len(alone["markers"]) + 5
    assert both["messages"][0].startswith("A larger picture (1600 × 1200) was read as well and gave ")
    assert (both["width"], both["height"]) == (800, 600)
    assert all(0 <= point["pixel"][0] < 800 and 0 <= point["pixel"][1] < 600 for point in both["points"])
    assert both["calibration"]["model"]["width"] == 800 and both["calibration"]["quality"] == "good"
    assert both["steadiness"]["deck_px"] < alone["steadiness"]["deck_px"]


async def test_a_still_that_cannot_be_taken_or_shows_another_view_leaves_the_live_picture_to_stand(still_hub):
    source = still_hub.get("side")
    source.show(picture(SMALL))
    source.fail = True
    result = await hub_api.camera_calibration_from_cards("side", {"cards": PLACES})
    assert result["messages"][0] == ("A larger picture could not be taken, so only the live picture was read: "
                                     "the camera is busy")
    assert result["calibration"] is not None

    source.fail = False
    source.large = picture(view(elevation=38.0, distance=880.0, width=1600, focal=1200.0))
    moved = await hub_api.camera_calibration_from_cards("side", {"cards": PLACES})
    assert "does not show the same view" in moved["messages"][0]
    assert len(moved["markers"]) == len(result["markers"])

    source.large = picture(SMALL)                                       # a "still" no larger than the live picture
    same = await hub_api.camera_calibration_from_cards("side", {"cards": PLACES})
    assert not any("larger picture" in message for message in same["messages"])


# -- through the main server ------------------------------------------------------------


class ServiceClient:
    """Stands in for the HTTP client: calls the vision service's own route function."""

    base_url = "http://vision.test"
    asked: list[dict] = []

    def request_json(self, path, method="GET", payload=None, timeout=5.0):
        assert (path, method) == ("/cameras/top/calibration/cards", "POST")
        ServiceClient.asked.append(payload)
        return asyncio.run(hub_api.camera_calibration_from_cards("top", payload))


def route(**parts):
    router = vision_routes.build_camera_router(require_enabled=lambda: None, client=ServiceClient, **parts)
    return next(item.endpoint for item in router.routes
                if item.path == "/api/vision/cameras/{camera_id}/calibration/cards")


async def test_the_server_places_the_cards_from_the_teachpoints_and_asks_the_service(hub):
    bravo = Bravo(mode="simulation")
    places = vision_scene.card_origins(bravo)["cards"]
    middle = np.asarray(places["5"]) + [deck_cards.CARD_WIDTH_MM / 2, deck_cards.CARD_HEIGHT_MM / 2, 0.0]
    camera = camera_at(middle + [0.0, 450.0, 540.0], middle, focal=960.0, width=1280, height=960)
    image = render.render(camera, [])
    for position, corner in places.items():
        image = cards.place_card(image, camera, int(position), corner)
    hub.get("top").show(finish(image))

    ServiceClient.asked = []
    from_cards = route(card_origins=lambda **options: vision_scene.card_origins(bravo, **options))
    result = await from_cards("top", None)
    assert ServiceClient.asked[0]["cards"] == places and ServiceClient.asked[0]["at"] is None
    assert result["placed"] == {"card_thickness_mm": 0.0, "raised_mm": {}}
    assert result["calibration"]["quality"] == "good"
    assert np.asarray(result["calibration"]["model"]["position_mm"]) == pytest.approx(camera.position, abs=15.0)

    # What the page was told about the cards goes into where they are taken to be.
    result = await from_cards("top", {"card_thickness_mm": 2.0, "raised_mm": {"5": 0.0}, "at": None})
    assert result["placed"] == {"card_thickness_mm": 2.0, "raised_mm": {"5": 0.0}}
    asked = ServiceClient.asked[1]["cards"]
    assert asked["1"] == pytest.approx(vision_scene.card_origins(bravo, thickness_mm=2.0)["cards"]["1"])
    # A card said to be thicker than it is no longer fits the picture as well, but it is the deck's
    # plane that moved, not one card: nothing is left out.
    assert [card["used"] for card in result["cards"]] == [True] * 9

    with pytest.raises(HTTPException) as wrong:
        await from_cards("top", {"card_thickness_mm": 50})
    assert wrong.value.status_code == 400 and "thickness" in wrong.value.detail


async def test_the_server_route_needs_vision_on_a_deck_model_and_a_taught_location(hub):
    def off():
        raise HTTPException(status_code=404, detail="Vision feature is disabled in the active profile")

    router = vision_routes.build_camera_router(require_enabled=off, client=ServiceClient,
                                               card_origins=lambda **options: {"cards": {}})
    disabled = next(item.endpoint for item in router.routes
                    if item.path == "/api/vision/cameras/{camera_id}/calibration/cards")
    with pytest.raises(HTTPException) as refused:
        await disabled("top", {})
    assert refused.value.status_code == 404

    with pytest.raises(HTTPException) as no_model:
        await route()("top", {})
    assert no_model.value.status_code == 503

    nothing_taught = {"cards": {}, "card_thickness_mm": 0.0, "raised_mm": {}}
    with pytest.raises(HTTPException) as untaught:
        await route(card_origins=lambda **options: nothing_taught)("top", {})
    assert untaught.value.status_code == 409
