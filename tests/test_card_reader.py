"""Reading the printed deck cards in a picture, and placing a camera from them.

Every picture here is drawn: pads through a known camera (``tests/fakes/render.py``)
with cards laid on them from the same layout the PDFs are printed from
(``tests/fakes/cards.py``). So each test knows where the camera really is and
can say how far out the answer is.
"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from pybravo.vision import card_reader, deck_cards
from tests.fakes import cards, render
from tests.test_vision_pose import camera_at

A1 = deck_cards.A1_OFFSETS_MM["384"]
DECK_Z = -140.0
TEACH = {position: (60.0 + ((position - 1) % 3) * 186.69, 40.0 + ((position - 1) // 3) * 109.093)
         for position in deck_cards.POSITIONS}
ORIGINS = {position: [tx - A1[0], ty - A1[1], DECK_Z] for position, (tx, ty) in TEACH.items()}
PADS = [render.box([tx - 17.12, ty - 13.97, DECK_Z - 35.08], [tx + 116.10, ty + 76.96, DECK_Z], render.PAD_COLOUR)
        for tx, ty in TEACH.values()]
CENTRE = np.array([TEACH[5][0] + 50.0, TEACH[5][1] + 30.0, DECK_Z])
# Places to judge an answer by: two corners of the deck, and two well above it.
CHECK = np.array([[60.0, 40.0, DECK_Z], [550.0, 330.0, DECK_Z], [300.0, 150.0, DECK_Z + 80.0], [60.0, 330.0, DECK_Z + 40.0]])


def view(elevation=50.0, distance=700.0, width=1280, focal=960.0, mirrored=False):
    """A camera in front of the deck, looking down at its middle from ``elevation`` degrees."""
    angle = np.radians(elevation)
    eye = CENTRE + distance * np.array([0.0, np.cos(angle), np.sin(angle)])
    return camera_at(eye, CENTRE, focal=focal, width=width, height=width * 3 // 4, mirrored=mirrored)


def picture(camera, on=deck_cards.POSITIONS, how=None, origins=ORIGINS):
    """The deck with cards on the positions ``on``. ``how`` gives a card ``turned`` or ``shown_as`` another."""
    image = render.render(camera, PADS)
    for position in on:
        image = cards.place_card(image, camera, position, origins[position], **(how or {}).get(position, {}))
    return finish(image)


def finish(image):
    """A little blur and sensor noise, as any real picture has."""
    image = cv2.GaussianBlur(image, (0, 0), 0.7)
    noise = np.random.default_rng(2).normal(0.0, 3.0, image.shape)
    return np.clip(image.astype(float) + noise, 0, 255).astype(np.uint8)


def place(camera, image, origins=ORIGINS):
    read = card_reader.read_markers(image)
    return read, card_reader.solve_from_cards(read["markers"], origins, camera.width, camera.height)


def out_by(result, camera):
    """How far the fitted camera puts the check places from where the real one does, in pixels, at worst."""
    return float(np.linalg.norm(result["solution"].model.project(CHECK) - camera.project(CHECK), axis=1).max())


def used(result):
    return [card["position"] for card in result["cards"] if card["used"]]


CAMERA = view()
ALL_NINE = picture(CAMERA)


def test_every_marker_read_is_a_card_marker_with_its_corners_where_they_are():
    read = card_reader.read_markers(ALL_NINE)
    assert read["mirrored"] is False
    found = {marker["id"]: marker for marker in read["markers"]}
    assert set(deck_cards.POSITIONS) <= set(found)                    # every position's own marker
    assert len(found) >= 50
    errors = []
    for marker in found.values():
        assert (marker["position"], marker["role"]) == deck_cards.decode_marker_id(marker["id"])
        printed = next(item for item in deck_cards.card_layout(marker["position"])["markers"] if item["id"] == marker["id"])
        ox, oy, oz = ORIGINS[marker["position"]]
        truth = CAMERA.project([[ox + x, oy + y, oz] for x, y in deck_cards.marker_corners_mm(printed)])
        out = np.linalg.norm(np.asarray(marker["corners"]) - truth, axis=1)
        # A large marker's corners are found to about half a pixel. A small one is under twenty pixels
        # across here, and now and then a corner of it is a couple of pixels out.
        assert out.max() < (1.5 if marker["role"] == "position" else 3.0), marker["id"]
        errors.extend(out.tolist())
    assert float(np.mean(errors)) < 1.0


def test_the_camera_is_placed_from_the_cards_alone():
    _, result = place(CAMERA, ALL_NINE)
    solution = result["solution"]
    assert result["problem"] == "" and used(result) == list(deck_cards.POSITIONS)
    assert solution.quality == "good" and solution.rms_px < 1.5 and solution.model.mirrored is False
    assert out_by(result, CAMERA) < 1.5
    assert float(np.linalg.norm(solution.model.position - CAMERA.position)) < 15.0
    assert result["steadiness"]["deck_px"] < 1.0 and result["steadiness"]["above_px"] < 1.0
    assert not any("pin the camera down" in message for message in result["messages"])
    # The points are ready to be sent to the save route: a label, a machine position and a pixel each.
    assert len(result["points"]) == 4 * sum(card["markers_used"] for card in result["cards"])
    assert all({"label", "world", "pixel", "error_px", "card", "marker"} <= set(point) for point in result["points"])
    assert all(card["error_px"] < 2.0 and card["note"] == "" for card in result["cards"])


def test_a_card_turned_round_is_left_out_and_said_to_be_turned_round():
    _, result = place(CAMERA, picture(CAMERA, how={4: {"turned": True}}))
    assert used(result) == [1, 2, 3, 5, 6, 7, 8, 9]
    assert "Card 4 is left out: it is turned round. The black corner goes to the back left." in result["messages"]
    assert out_by(result, CAMERA) < 1.5 and result["solution"].quality == "good"
    assert not any(point["card"] == 4 for point in result["points"])


def test_cards_on_each_others_positions_are_left_out_and_each_is_said_to_be_where_it_is():
    _, result = place(CAMERA, picture(CAMERA, how={4: {"shown_as": 6}, 6: {"shown_as": 4}}))
    assert used(result) == [1, 2, 3, 5, 7, 8, 9]
    assert "Card 4 is left out: it is on position 6." in result["messages"]
    assert "Card 6 is left out: it is on position 4." in result["messages"]
    assert out_by(result, CAMERA) < 1.5


def test_two_cards_that_contradict_each_other_place_nothing():
    _, result = place(CAMERA, picture(CAMERA, on=(1, 5), how={1: {"shown_as": 5}, 5: {"shown_as": 1}}))
    assert result["solution"] is None and result["points"] == [] and result["steadiness"] is None
    assert "do not agree about where the camera is" in result["problem"]
    assert [card["used"] for card in result["cards"]] == [False, False]


def test_a_mirrored_picture_is_read_and_the_camera_is_known_to_be_flipped():
    camera = view(mirrored=True)
    read, result = place(camera, picture(camera))
    assert read["mirrored"] is True and len(read["markers"]) >= 50
    assert result["solution"].model.mirrored is True and out_by(result, camera) < 1.5
    assert any("mirror image" in warning for warning in result["solution"].warnings)


def test_a_fit_from_too_little_is_called_loose_however_well_it_fits_its_own_points():
    camera = view(elevation=18.0, distance=900.0, width=800, focal=600.0)
    read, result = place(camera, picture(camera))
    assert 3 <= len(read["markers"]) <= 8                              # from this low, only the nearest markers read
    solution = result["solution"]
    assert solution.quality == "good"                                  # its own points agree...
    assert result["steadiness"]["deck_px"] > card_reader.LOOSE_PX      # ...but say little about the rest of the deck
    assert any("do not pin the camera down well" in message for message in result["messages"])
    # The estimate is not an alarm that always rings: a full deck from the same height is steadier.
    higher = view(elevation=35.0, distance=900.0, width=800, focal=600.0)
    assert place(higher, picture(higher))[1]["steadiness"]["deck_px"] < 1.5


def test_one_card_places_the_camera_but_is_said_not_to_be_enough():
    _, result = place(CAMERA, picture(CAMERA, on=(5,)))
    assert used(result) == [5] and result["solution"] is not None
    assert any("Only one card was used" in message for message in result["messages"])


def test_a_card_raised_to_a_known_height_takes_the_points_out_of_one_plane():
    raised = {**ORIGINS, 5: [ORIGINS[5][0], ORIGINS[5][1], DECK_Z + 44.0]}
    image = picture(CAMERA, origins=raised)
    _, told = place(CAMERA, image, raised)
    assert used(told) == list(deck_cards.POSITIONS) and out_by(told, CAMERA) < 1.5
    assert not any("one plane" in warning for warning in told["solution"].warnings)
    _, flat = place(CAMERA, ALL_NINE)
    assert any("one plane" in warning for warning in flat["solution"].warnings)
    # Not told about the height, the reader sees a card that does not line up, and leaves it out.
    _, untold = place(CAMERA, image)
    assert used(untold) == [1, 2, 3, 4, 6, 7, 8, 9]
    assert any(message.startswith("Card 5 is left out: it does not line up") for message in untold["messages"])


def test_standing_markers_are_named_and_never_measured_from():
    image = render.render(CAMERA, PADS)
    for position in (1, 3, 7, 9):
        image = cards.place_card(image, CAMERA, position, ORIGINS[position])
    foot = [ORIGINS[5][0] + 64.0, ORIGINS[5][1] + 60.0, DECK_Z]
    image = finish(cards.place_standing_marker(image, CAMERA, 5, foot))
    read, result = place(CAMERA, image)
    front, _ = deck_cards.standing_marker_ids(5)
    assert front in {marker["id"] for marker in read["markers"]}
    assert result["standing"] == [5] and used(result) == [1, 3, 7, 9]
    assert not any(point["marker"] == front for point in result["points"])
    assert any(message.startswith("Standing markers seen for position 5.") for message in result["messages"])
    # On its own a standing marker says which position it is on, and places nothing.
    alone = finish(cards.place_standing_marker(render.render(CAMERA, PADS), CAMERA, 5, foot))
    _, result = place(CAMERA, alone)
    assert result["standing"] == [5] and result["solution"] is None
    assert result["problem"] == "No card was read in the picture."


def test_a_card_on_a_position_with_no_taught_location_is_not_used():
    taught = {position: origin for position, origin in ORIGINS.items() if position != 8}
    _, result = place(CAMERA, ALL_NINE, taught)
    assert 8 not in used(result) and out_by(result, CAMERA) < 1.5
    assert "Position 8 has no taught location, so its card cannot be used." in result["messages"]
    assert next(card for card in result["cards"] if card["position"] == 8)["note"] == "no taught location"


def test_nothing_is_read_where_there_are_no_cards():
    empty = finish(render.render(CAMERA, PADS))
    noise = np.random.default_rng(5).integers(0, 255, (960, 1280, 3), dtype=np.uint8)
    blocks = cv2.resize(np.random.default_rng(6).integers(0, 2, (60, 80), dtype=np.uint8) * 255, (1280, 960),
                        interpolation=cv2.INTER_NEAREST)
    for image in (empty, noise, blocks):
        assert card_reader.read_markers(image)["markers"] == []
    _, result = place(CAMERA, empty)
    assert result["solution"] is None and result["problem"] == "No card was read in the picture."


def test_too_few_markers_are_not_made_into_a_camera():
    read = card_reader.read_markers(ALL_NINE)
    two = [marker for marker in read["markers"] if marker["id"] in (5, 9)]
    result = card_reader.solve_from_cards(two, ORIGINS, CAMERA.width, CAMERA.height)
    assert result["solution"] is None and "Too few markers" in result["problem"]


def test_how_loose_a_fit_is_follows_how_much_it_was_given():
    _, result = place(CAMERA, ALL_NINE)
    model, points = result["solution"].model, result["points"]
    probes = np.array([ORIGINS[1], ORIGINS[9]])
    everything = card_reader.could_be_out_px(model, points, probes)
    one_card = card_reader.could_be_out_px(model, [point for point in points if point["card"] == 1], probes)
    one_marker = card_reader.could_be_out_px(model, [point for point in points if point["marker"] == 1], probes)
    assert everything < 0.5 < one_card < one_marker
    # A known focal length is one thing fewer to be unsure of.
    assert card_reader.could_be_out_px(model, points, probes, focal_fixed=True) <= everything


@pytest.mark.parametrize("turned", [False, True])
def test_a_marker_gives_its_four_corners_as_points_on_the_card(turned):
    marker = {"id": 30, "position": 3, "role": "small-0", "corners": [[1.0, 2.0], [3.0, 2.0], [3.0, 4.0], [1.0, 4.0]]}
    points = card_reader.marker_points(marker, [100.0, 200.0, -140.0], turned)
    printed = next(item for item in deck_cards.card_layout(3)["markers"] if item["id"] == 30)
    for point, (x, y), pixel in zip(points, deck_cards.marker_corners_mm(printed), marker["corners"], strict=True):
        if turned:
            x, y = deck_cards.CARD_WIDTH_MM - x, deck_cards.CARD_HEIGHT_MM - y
        assert point["world"] == pytest.approx([100.0 + x, 200.0 + y, -140.0]) and point["pixel"] == pixel
        assert point["card"] == 3 and point["marker"] == 30 and point["label"].startswith("Card 3, small marker 0, corner")


# -- a camera's larger still --------------------------------------------------------------

SMALL = view(elevation=35.0, distance=900.0, width=800, focal=600.0)
LARGE = view(elevation=35.0, distance=900.0, width=1600, focal=1200.0)       # the same view at twice the size


def corner_errors(markers, camera):
    """How far each marker's corners are from where ``camera`` sees them, at worst, by marker number."""
    errors = {}
    for marker in markers:
        printed = next(item for item in deck_cards.card_layout(marker["position"])["markers"] if item["id"] == marker["id"])
        ox, oy, oz = ORIGINS[marker["position"]]
        truth = camera.project([[ox + x, oy + y, oz] for x, y in deck_cards.marker_corners_mm(printed)])
        errors[marker["id"]] = float(np.linalg.norm(np.asarray(marker["corners"]) - truth, axis=1).max())
    return errors


def test_a_larger_picture_of_the_same_view_adds_the_markers_too_small_to_read_in_the_live_one():
    live = card_reader.read_markers(picture(SMALL))["markers"]
    still = card_reader.read_markers(picture(LARGE))["markers"]
    merged, note = card_reader.add_larger_picture(live, (800, 600), still, (1600, 1200))
    gained = len(merged) - len(live)
    assert gained >= 5 and note == f"A larger picture (1600 × 1200) was read as well and gave {gained} more markers."
    assert {marker["id"] for marker in merged} == {marker["id"] for marker in live} | {marker["id"] for marker in still}
    # Everything is given in the live picture's pixels, where the camera's position will be used.
    assert max(corner_errors(merged, SMALL).values()) < 2.0
    # And the camera placed from the lot is pinned down better than from the live picture alone.
    alone = card_reader.solve_from_cards(live, ORIGINS, 800, 600)
    together = card_reader.solve_from_cards(merged, ORIGINS, 800, 600)
    assert together["steadiness"]["deck_px"] < alone["steadiness"]["deck_px"]
    assert out_by(together, SMALL) < 1.5


def test_a_larger_picture_that_does_not_show_the_same_view_is_left_out():
    live = card_reader.read_markers(picture(SMALL))["markers"]
    moved = view(elevation=38.0, distance=880.0, width=1600, focal=1200.0)          # the camera was knocked in between
    elsewhere = card_reader.read_markers(picture(moved))["markers"]
    merged, note = card_reader.add_larger_picture(live, (800, 600), elsewhere, (1600, 1200))
    assert merged == live and "does not show the same view" in note

    cropped = view(elevation=35.0, distance=900.0, width=1600, focal=1500.0)        # a still that is a crop, not the whole view
    merged, note = card_reader.add_larger_picture(live, (800, 600), card_reader.read_markers(picture(cropped))["markers"],
                                                  (1600, 1200))
    assert merged == live and "does not show the same view" in note

    still = card_reader.read_markers(picture(LARGE))["markers"]
    merged, note = card_reader.add_larger_picture(live, (800, 600), still, (1600, 900))
    assert merged == live and "different shape" in note


def test_a_larger_picture_is_not_believed_without_a_marker_in_common_or_when_it_is_no_larger():
    live = card_reader.read_markers(picture(SMALL))["markers"]
    still = card_reader.read_markers(picture(LARGE))["markers"]
    shared = {marker["id"] for marker in live}
    others = [marker for marker in still if marker["id"] not in shared]
    assert others
    merged, note = card_reader.add_larger_picture(live, (800, 600), others, (1600, 1200))
    assert merged == live and "No marker was read in both" in note
    assert card_reader.add_larger_picture([], (800, 600), still, (1600, 1200))[0] == []
    assert card_reader.add_larger_picture(live, (800, 600), live, (800, 600)) == (live, "")
    assert card_reader.add_larger_picture(live, (800, 600), [], (1600, 1200)) == (live, "")
