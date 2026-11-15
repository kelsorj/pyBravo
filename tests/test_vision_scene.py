"""The expected scene handed to camera views is the collision scene's geometry, restated."""

from types import SimpleNamespace

import pytest

from pybravo.bravo import Bravo
from pybravo.web import vision_scene


def _deck_with_labware():
    bravo = Bravo(mode="simulation")
    placed = []
    for definition in bravo._labware_catalog.list_definitions():
        location = (2, 5, 9)[len(placed)]
        try:
            bravo.set_labware(location, definition.id)
        except Exception:
            continue
        item = bravo._deck.get_stack(location).top
        if item is None or not (item.length > 0 and item.width > 0 and item.height > 0):
            continue
        placed.append(location)
        if len(placed) == 3:
            break
    assert placed, "the simulation catalog offers nothing that can be placed"
    return bravo, placed


def test_pads_and_labware_match_the_collision_scene_exactly():
    pytest.importorskip("superdex.physics")
    from pybravo.physics.scene import BravoCollisionScene

    bravo, placed = _deck_with_labware()
    scene = BravoCollisionScene(bravo)
    scene.backend = SimpleNamespace(add_box=lambda *args, **kwargs: None)
    scene._add_deck()
    authority = {}
    for record in scene._geometry_record():
        if record["part"] == "lid":
            continue
        parts = record["body"].split("/")
        authority["/".join(parts[:3]) if parts[0] == "labware" else record["body"]] = record

    ours = {box["id"]: box for box in vision_scene.expected_scene(bravo)["boxes"]}
    assert set(ours) == set(authority)
    assert {f"labware/{location}/0" for location in placed} <= set(ours)
    for name, box in ours.items():
        assert box["lower_mm"] == pytest.approx(authority[name]["lower_mm"], abs=1e-9), name
        assert box["upper_mm"] == pytest.approx(authority[name]["upper_mm"], abs=1e-9), name


def test_every_pad_offers_its_four_top_corners_as_named_points():
    bravo = Bravo(mode="simulation")
    scene = vision_scene.expected_scene(bravo)
    assert scene["frame"] == "machine_xyz_z_up_mm"
    pads = [box for box in scene["boxes"] if box["kind"] == "pad"]
    assert [pad["location"] for pad in pads] == list(range(1, 10))
    assert len(scene["points"]) == 36 and len({point["id"] for point in scene["points"]}) == 36
    pad = pads[0]
    corners = {point["id"].rsplit("/", 1)[1]: point["world"] for point in scene["points"] if point["location"] == 1}
    assert corners["back-left"] == [pad["lower_mm"][0], pad["lower_mm"][1], pad["upper_mm"][2]]
    assert corners["front-right"] == [pad["upper_mm"][0], pad["upper_mm"][1], pad["upper_mm"][2]]
    assert scene["points"][0]["label"] == "Position 1 pad, top back-left corner"
    # A pad is its footprint around the teachpoint, 35.08 mm thick, top at the taught height.
    assert pad["upper_mm"][0] - pad["lower_mm"][0] == pytest.approx(133.22)
    assert pad["upper_mm"][2] - pad["lower_mm"][2] == pytest.approx(35.08)


def test_labware_of_unknown_size_is_left_out_along_with_anything_resting_on_it():
    bravo, placed = _deck_with_labware()
    location = placed[0]
    stack = bravo._deck.get_stack(location)
    real = stack.top
    ghost = SimpleNamespace(name="Unmeasured plate", length=0.0, width=85.0, height=14.0, stack_height=14.0,
                            metadata={}, is_lidded=False, id="ghost")
    real_get_stack = bravo._deck.get_stack
    bravo._deck.get_stack = lambda loc: (SimpleNamespace(items=[ghost, real], top=real)
                                         if loc == location else real_get_stack(loc))
    ids = {box["id"] for box in vision_scene.expected_scene(bravo)["boxes"]}
    assert f"deck/{location}" in ids and not any(name.startswith(f"labware/{location}/") for name in ids)


def test_the_head_is_placed_from_reported_positions_and_the_teach_tip_length():
    head = {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": 50.0, "tips_on": False,
            "attached_tip_length_mm": None}
    (body,) = vision_scene.head_boxes({"X": 100.0, "Y": 40.0, "Z": 120.0}, head)
    # With the teach tip on, its end would be at -Z; the barrels end one tip length above that.
    assert body["lower_mm"] == [90.0, 30.0, -70.0]
    assert body["upper_mm"] == [100.0 + 99.0 + 10.0, 40.0 + 63.0 + 10.0, -70.0 + 120.0]

    with_tips = {**head, "tips_on": True, "attached_tip_length_mm": 39.0}
    body, tips = vision_scene.head_boxes({"X": 100.0, "Y": 40.0, "Z": 120.0}, with_tips)
    assert tips["id"] == "head/tips" and tips["upper_mm"][2] == body["lower_mm"][2] == -70.0
    assert tips["lower_mm"] == [95.5, 35.5, -109.0]                 # shorter tips end above where the teach tip would

    fine = {**head, "rows": 16, "cols": 24, "pitch_mm": 4.5}
    (body,) = vision_scene.head_boxes({"X": 0.0, "Y": 0.0, "Z": 0.0}, fine)
    assert body["upper_mm"][0] == pytest.approx(23 * 4.5 + 10.0)


def test_the_head_is_not_drawn_when_it_cannot_be_placed():
    head = {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": None}
    assert vision_scene.head_boxes({"X": 1.0, "Y": 2.0, "Z": 3.0}, head) == []
    known = {**head, "teach_tip_length_mm": 50.0}
    assert vision_scene.head_boxes({"X": 1.0, "Y": 2.0}, known) == []
    assert vision_scene.head_boxes({"X": 1.0, "Y": float("nan"), "Z": 3.0}, known) == []


def test_head_parameters_follow_the_head_type():
    bravo = Bravo(mode="simulation")
    parameters = vision_scene.head_parameters(bravo)
    assert parameters["rows"] * parameters["pitch_mm"] == pytest.approx(72.0)
    assert parameters["cols"] == parameters["rows"] * 3 // 2 and parameters["tips_on"] is False
