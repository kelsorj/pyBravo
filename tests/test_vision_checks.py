"""The deck occupancy check, on pictures of known scenes.

Each picture is drawn from boxes through a known camera (``tests/fakes/render.py``),
so what is on the deck is known exactly. The properties protected: it finds
what is there under ordinary noise, lighting drift and a small camera shake;
and when it cannot see, it says unknown instead of passing.
"""

import numpy as np
import pytest

from pybravo.vision import checks
from tests.fakes import render
from tests.test_vision_pose import camera_at

DECK_Z = -140.0
ABOVE = camera_at(eye=(200.0, 520.0, 330.0), target=(200.0, 130.0, DECK_Z), focal=640.0)      # high, in front
LOW = camera_at(eye=(200.0, 560.0, -118.0), target=(200.0, 150.0, DECK_Z), focal=560.0)       # barely above the deck


def teachpoint(location):
    row, col = divmod(location - 1, 3)
    return 10.0 + col * 140.0, 10.0 + row * 100.0


def pad(location):
    tx, ty = teachpoint(location)
    return render.box((tx - 17.12, ty - 13.97, DECK_Z - 35.08), (tx + 116.10, ty + 76.96, DECK_Z), render.PAD_COLOUR)


def plate(location, height=14.4, colour=render.PLATE_COLOUR):
    tx, ty = teachpoint(location)
    return render.box((tx - 14.38, ty - 11.24, DECK_Z), (tx + 113.38, ty + 74.24, DECK_Z + height), colour, texture=True)


def region(location):
    tx, ty = teachpoint(location)
    return {"lower_mm": [tx - 12.0, ty - 9.0, DECK_Z], "upper_mm": [tx + 111.0, ty + 72.0, DECK_Z + 15.0]}


def scene(occupied=()):
    return [pad(location) for location in range(1, 10)] + [plate(location) for location in occupied]


def ask(expected_occupied=(), only=range(1, 10)):
    return [{"location": location, "expected_occupied": location in expected_occupied, "label": "Plate",
             "region": region(location)} for location in only]


def run(camera, occupied, expected, **picture):
    reference = render.render(camera, scene())
    current = render.render(camera, scene(occupied), **picture)
    findings = checks.check_deck(camera="top", matrix=camera.matrix.tolist(), reference=reference, current=current,
                                 locations=ask(expected))
    return {finding["location"]: finding for finding in findings}


def test_an_empty_deck_reads_as_empty_through_noise_dimmer_light_and_a_small_shake():
    for picture in ({}, {"noise": 4.0}, {"brightness": 0.75, "noise": 3.0}, {"brightness": 1.2},
                    {"shift": (1.5, -1.0), "noise": 3.0}):
        findings = run(ABOVE, occupied=(), expected=(), **picture)
        assert {finding["observed"] for finding in findings.values()} == {"empty"}, picture
        assert {finding["verdict"] for finding in findings.values()} == {"ok"}, picture
        assert all(finding["confidence"] > 0.5 for finding in findings.values()), picture


def test_labware_where_the_model_expects_it_passes_and_everything_else_is_named():
    findings = run(ABOVE, occupied=(2, 5, 7), expected=(2, 7, 9), noise=3.0, brightness=0.9)
    assert findings[2]["verdict"] == "ok" and findings[2]["observed"] == "occupied"
    assert findings[7]["verdict"] == "ok"
    assert findings[5]["verdict"] == "mismatch" and "deck model says it is empty" in findings[5]["reason"]
    assert findings[9]["verdict"] == "mismatch" and "looks empty" in findings[9]["reason"]
    for location in (1, 3, 4, 6, 8):
        assert findings[location]["verdict"] == "ok" and findings[location]["observed"] == "empty", location
    assert findings[5]["region_px"] and findings[5]["change"] > checks.DIFFERENT_ABOVE


def test_a_position_hidden_behind_a_nearer_one_is_unknown_never_empty():
    """A low camera in front sees the front row; the rows behind are hidden by whatever could stand in front."""
    findings = run(LOW, occupied=(8,), expected=(8,))
    assert findings[8]["verdict"] == "ok"                                   # front row, in plain view
    hidden = [finding for finding in findings.values() if "hidden behind position" in finding["reason"]]
    assert hidden, "this camera should not be able to see every row"
    assert all(finding["observed"] == "unknown" and finding["verdict"] == "unknown" for finding in hidden)
    # An unexpected plate in a hidden position is not waved through as empty.
    findings = run(LOW, occupied=(2,), expected=())
    assert findings[2]["verdict"] != "ok"


def test_a_plate_in_front_does_not_make_the_position_behind_it_look_occupied():
    findings = run(ABOVE, occupied=(8,), expected=(8,))
    assert findings[8]["verdict"] == "ok"
    assert findings[5]["observed"] in ("empty", "unknown") and findings[5]["verdict"] != "mismatch"


def test_it_will_not_judge_what_it_cannot_see_properly():
    reference = render.render(ABOVE, scene())
    matrix = ABOVE.matrix.tolist()

    dark = (render.render(ABOVE, scene((5,))).astype(float) * 0.05).astype(np.uint8)
    findings = checks.check_deck(camera="top", matrix=matrix, reference=reference, current=dark, locations=ask())
    assert {finding["verdict"] for finding in findings} == {"unknown"}
    assert all("too dark" in finding["reason"] for finding in findings)

    washed = np.full_like(reference, 255)
    findings = checks.check_deck(camera="top", matrix=matrix, reference=reference, current=washed, locations=ask())
    assert all("washed out" in finding["reason"] for finding in findings)

    smaller = reference[::2, ::2].copy()
    findings = checks.check_deck(camera="top", matrix=matrix, reference=reference, current=smaller, locations=ask())
    assert {finding["verdict"] for finding in findings} == {"unknown"}

    far_away = [{"location": 1, "expected_occupied": False,
                 "region": {"lower_mm": [-3000.0, -200.0, DECK_Z], "upper_mm": [-2900.0, -120.0, DECK_Z + 15.0]}}]
    (finding,) = checks.check_deck(camera="top", matrix=matrix, reference=reference, current=reference,
                                   locations=far_away)
    assert finding["verdict"] == "unknown" and "outside the picture" in finding["reason"]

    behind = [{"location": 1, "expected_occupied": False,
               "region": {"lower_mm": [150.0, 900.0, 300.0], "upper_mm": [250.0, 1000.0, 320.0]}}]
    (finding,) = checks.check_deck(camera="top", matrix=matrix, reference=reference, current=reference, locations=behind)
    assert finding["verdict"] == "unknown" and "behind the camera" in finding["reason"]


def test_the_head_over_a_position_makes_it_unknown():
    tx, ty = teachpoint(5)
    head = {"lower_mm": [tx - 10.0, ty - 10.0, DECK_Z + 20.0], "upper_mm": [tx + 109.0, ty + 73.0, DECK_Z + 140.0]}
    reference = render.render(ABOVE, scene())
    with_head = render.render(ABOVE, scene() + [render.box(head["lower_mm"], head["upper_mm"], render.HEAD_COLOUR)])
    findings = {finding["location"]: finding for finding in checks.check_deck(
        camera="top", matrix=ABOVE.matrix.tolist(), reference=reference, current=with_head, locations=ask(),
        exclude_boxes=[head])}
    assert findings[5]["verdict"] == "unknown" and "head is in the way" in findings[5]["reason"]
    assert findings[7]["verdict"] == "ok" and findings[9]["verdict"] == "ok"
    # Without being told about the head, the same picture would be a false alarm; being told is what prevents it.
    untold = {finding["location"]: finding for finding in checks.check_deck(
        camera="top", matrix=ABOVE.matrix.tolist(), reference=reference, current=with_head, locations=ask())}
    assert untold[5]["verdict"] == "mismatch"


def test_a_change_too_slight_to_call_is_left_uncalled():
    reference = np.full((600, 800, 3), 120, np.uint8)
    mask = checks.polygon_mask((600, 800), [(100, 100), (300, 100), (300, 300), (100, 300)])
    slight = reference.copy()
    slight[100:300, 100:300] = 133                                        # a shade lighter: a shadow, perhaps
    comparison = checks.compare_region(reference, slight, mask)
    assert checks.SAME_BELOW < comparison.change < checks.DIFFERENT_ABOVE
    same = checks.compare_region(reference, reference, mask)
    assert same.change == 0.0
    tiny = checks.polygon_mask((600, 800), [(10, 10), (14, 10), (14, 14), (10, 14)])
    assert checks.compare_region(reference, reference, tiny).change is None


def test_two_cameras_agreeing_decide_and_two_disagreeing_do_not():
    def finding(camera, observed, verdict, confidence, reason=""):
        return {"check": "deck_occupancy", "target": "deck/5", "location": 5, "camera": camera, "expected": "empty",
                "observed": observed, "verdict": verdict, "confidence": confidence, "reason": reason}

    (agree,) = checks.combine_findings([[finding("top", "empty", "ok", 0.7)], [finding("side", "empty", "ok", 0.9)]])
    assert agree["verdict"] == "ok" and agree["confidence"] == 0.9 and agree["cameras"] == ["top", "side"]
    (one_blind,) = checks.combine_findings([[finding("top", "occupied", "mismatch", 0.8)],
                                           [finding("side", "unknown", "unknown", 0.0, "hidden")]])
    assert one_blind["verdict"] == "mismatch" and one_blind["camera"] == "top"
    (disagree,) = checks.combine_findings([[finding("top", "occupied", "mismatch", 0.8)],
                                          [finding("side", "empty", "ok", 0.9)]])
    assert disagree["verdict"] == "unknown" and "cameras disagree" in disagree["reason"]
    (blind,) = checks.combine_findings([[finding("top", "unknown", "unknown", 0.0, "too dark")],
                                       [finding("side", "unknown", "unknown", 0.0, "hidden")]])
    assert blind["verdict"] == "unknown" and "top: too dark" in blind["reason"] and "side: hidden" in blind["reason"]
    assert checks.combine_findings([]) == []


def test_pictures_decode_and_rubbish_does_not():
    picture = render.render(ABOVE, scene((5,)))
    assert checks.decode(render.jpeg(picture)).shape == picture.shape
    assert checks.decode(b"not a picture") is None


# -- is something on the head that was not there before the step -------------------

from pybravo.web import vision_scene  # noqa: E402

HEAD = {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": 50.0, "tips_on": False,
        "attached_tip_length_mm": None}
TIP_LENGTH = 46.0
# Level with the tips, in front of the deck: the view a side camera has.
SIDE_ON = camera_at(eye=(180.0, 620.0, DECK_Z + 70.0), target=(180.0, 100.0, DECK_Z + 60.0), focal=600.0)


def head_at(location, lift=30.0):
    """Axis positions with the A1 teach-tip end ``lift`` mm above the plate pad at a location."""
    tx, ty = teachpoint(location)
    return {"X": tx, "Y": ty, "Z": -(DECK_Z + lift)}


def head_scene(positions, tips):
    (body,) = vision_scene.head_boxes(positions, HEAD)
    boxes = scene((8,)) + [render.box(body["lower_mm"], body["upper_mm"], render.HEAD_COLOUR)]
    if tips:
        region = vision_scene.tips_box(positions, HEAD, TIP_LENGTH)
        boxes.append(render.box(region["lower_mm"], region["upper_mm"], tips, texture=True))
    return boxes


PALE_TIPS = (200, 205, 210)          # stand out against the dark room behind
DARK_TIPS = (48, 42, 38)             # almost the colour of what is behind them


def tips_check(expected, tips_now, before=1, after=8, tell_about_head=True, **picture):
    if tips_now is True:
        tips_now = PALE_TIPS
    then, now = head_at(before), head_at(after)
    reference = render.render(SIDE_ON, head_scene(then, tips=False))
    current = render.render(SIDE_ON, head_scene(now, tips=tips_now), **picture)
    return checks.check_region(
        camera="side", matrix=SIDE_ON.matrix.tolist(), reference=reference, current=current,
        region=vision_scene.tips_box(now, HEAD, TIP_LENGTH), expected=expected, check="tips_on_head",
        target="head/tips", label="tips",
        exclude_boxes=vision_scene.head_boxes(now, HEAD) if tell_about_head else [],
        # Where the head, and anything hanging under it, was in the earlier picture.
        reference_exclude_boxes=vision_scene.head_boxes(then, HEAD) + [vision_scene.tips_box(then, HEAD, TIP_LENGTH)])


def test_tips_that_should_be_on_the_head_are_seen_or_missed():
    there = tips_check("present", tips_now=True, noise=3.0, brightness=0.9)
    assert there["observed"] == "present" and there["verdict"] == "ok" and there["check"] == "tips_on_head"
    missing = tips_check("present", tips_now=False, noise=3.0)
    assert missing["observed"] == "absent" and missing["verdict"] == "mismatch"


def test_tips_that_should_have_gone_are_seen_to_be_gone_or_still_there():
    gone = tips_check("absent", tips_now=False, noise=3.0, shift=(1.0, 0.5))
    assert gone["observed"] == "absent" and gone["verdict"] == "ok"
    stuck = tips_check("absent", tips_now=True)
    assert stuck["observed"] == "present" and stuck["verdict"] == "mismatch"


def test_the_head_itself_is_not_mistaken_for_tips():
    """The head arrives with the tips. Told where the head is, the check looks only at the space under it."""
    bare = tips_check("absent", tips_now=False)
    assert bare["verdict"] == "ok"
    assert bare["change"] < checks.SAME_BELOW


def test_tips_the_colour_of_what_is_behind_them_are_missed():
    """A known weakness, pinned so it is not forgotten: no contrast, no detection.

    Dark tips in front of a dark room read as "nothing there". This is why the
    tip zone wants a plain, lit backdrop. If this starts passing as "present",
    the method has improved and the documentation should say so.
    """
    unseen = tips_check("present", tips_now=DARK_TIPS)
    assert unseen["observed"] != "present"


def test_a_before_picture_that_already_had_the_head_there_cannot_be_compared():
    stayed = tips_check("present", tips_now=True, before=8, after=8)
    assert stayed["verdict"] == "unknown" and "already there" in stayed["reason"]


def test_tips_out_of_the_cameras_view_are_unknown():
    now = head_at(8)
    region = vision_scene.tips_box(now, HEAD, TIP_LENGTH)
    picture = render.render(SIDE_ON, head_scene(now, tips=PALE_TIPS))
    away = camera_at(eye=(180.0, 620.0, DECK_Z + 70.0), target=(2000.0, 620.0, DECK_Z + 60.0))
    finding = checks.check_region(camera="side", matrix=away.matrix.tolist(), reference=picture, current=picture,
                                  region=region, expected="present", check="tips_on_head", target="head/tips")
    assert finding["verdict"] == "unknown" and ("outside the picture" in finding["reason"]
                                                or "behind the camera" in finding["reason"])


def test_where_tips_would_be_follows_the_head_and_the_tip_length():
    positions = {"X": 100.0, "Y": 40.0, "Z": 120.0}
    region = vision_scene.tips_box(positions, HEAD, 46.0)
    assert region == {"lower_mm": [95.5, 35.5, -70.0 - 46.0], "upper_mm": [100.0 + 99.0 + 4.5, 40.0 + 63.0 + 4.5, -70.0]}
    for unknown in (None, 0, -5):
        assert vision_scene.tips_box(positions, HEAD, unknown) is None
    assert vision_scene.tips_box({"X": 1.0}, HEAD, 46.0) is None
    assert vision_scene.tips_box(positions, {**HEAD, "teach_tip_length_mm": None}, 46.0) is None


# -- one whole picture against another -----------------------------------------------


def test_the_same_scene_twice_is_the_same_through_noise_light_and_shake():
    reference = render.render(ABOVE, scene((2, 7)))
    for picture in ({"noise": 4.0}, {"brightness": 0.8, "noise": 3.0}, {"shift": (1.0, -1.0), "noise": 2.0}):
        result = checks.compare_pictures(reference, render.render(ABOVE, scene((2, 7)), **picture))
        assert result["verdict"] == "same", (picture, result["changed"])


def test_a_plate_in_the_wrong_place_is_found_and_located():
    reference = render.render(ABOVE, scene((2, 7)))
    current = render.render(ABOVE, scene((2, 8)), noise=3.0)          # 7 is empty, 8 has the plate
    result = checks.compare_pictures(reference, current)
    assert result["verdict"] == "different" and result["changed_cells"] >= checks.PICTURE_DIFFERENT_CELLS
    assert result["grid"] == [16, 12] and result["width"] == 800
    # The cells that changed are where positions 7 and 8 are, not all over the picture.
    regions = {}
    for location in (2, 7, 8):
        outline = np.array(checks.projection.project_box(ABOVE.matrix.tolist(), **{
            "lower": region(location)["lower_mm"], "upper": region(location)["upper_mm"]})["outline"])
        regions[location] = (outline[:, 0].min(), outline[:, 1].min(), outline[:, 0].max(), outline[:, 1].max())

    def touches(cell, box):
        x0, y0, x1, y1 = cell["box"]
        return x0 < box[2] and x1 > box[0] and y0 < box[3] and y1 > box[1]

    assert any(touches(cell, regions[7]) for cell in result["cells"])
    assert any(touches(cell, regions[8]) for cell in result["cells"])
    assert len(result["cells"]) < 60


def test_pictures_that_cannot_be_compared_are_unknown():
    reference = render.render(ABOVE, scene())
    assert checks.compare_pictures(reference, reference[::2, ::2].copy())["verdict"] == "unknown"
    dark = (reference.astype(float) * 0.04).astype(np.uint8)
    assert checks.compare_pictures(reference, dark)["verdict"] == "unknown"


def test_one_plate_more_or_less_is_a_difference_and_camera_shake_is_not():
    reference = render.render(ABOVE, scene((2,)))
    for shift in ((1.5, -1.0), (3.0, 2.0), (-6.0, 4.0)):
        shaken = checks.compare_pictures(reference, render.render(ABOVE, scene((2,)), noise=3.0, shift=shift))
        assert shaken["verdict"] == "same" and shaken["changed_cells"] == 0, shift
        assert shaken["shake_px"] == pytest.approx(list(shift), abs=0.6)
    for occupied in ((2, 7), (2, 3), ()):
        result = checks.compare_pictures(reference, render.render(ABOVE, scene(occupied), noise=3.0, shift=(3.0, -2.0)))
        assert result["verdict"] == "different", occupied


def test_a_camera_that_has_been_knocked_is_reported_as_moved_not_as_a_changed_deck():
    reference = render.render(ABOVE, scene((2,)))
    knocked = render.render(ABOVE, scene((2,)), noise=3.0, shift=(22.0, -5.0))
    result = checks.compare_pictures(reference, knocked)
    assert result["verdict"] == "unknown" and result["reason"] == checks.CAMERA_MOVED
    picture, shift, problem = checks.steady(reference, knocked)
    assert problem == checks.CAMERA_MOVED and shift is None and picture is knocked


# -- tips compared with each other ----------------------------------------------------


def tip_columns(positions, length=TIP_LENGTH):
    """One box per column of tips under the head, as the server works them out."""
    region = vision_scene.tips_box(positions, HEAD, length)
    pitch = HEAD["pitch_mm"]
    return [{"index": column,
             "lower_mm": [positions["X"] + (column - 0.5) * pitch, region["lower_mm"][1], region["lower_mm"][2]],
             "upper_mm": [positions["X"] + (column + 0.5) * pitch, region["upper_mm"][1], region["upper_mm"][2]]}
            for column in range(HEAD["cols"])]


def tips_with_liquid(positions, fill_mm, length=TIP_LENGTH):
    """The head with twelve columns of pale tips, each holding dark liquid to a given height."""
    (body,) = vision_scene.head_boxes(positions, HEAD)
    boxes = scene() + [render.box(body["lower_mm"], body["upper_mm"], render.HEAD_COLOUR)]
    for column in tip_columns(positions, length):
        (x0, y0, z0), (x1, y1, z1) = column["lower_mm"], column["upper_mm"]
        level = fill_mm[column["index"]]
        boxes.append(render.box((x0 + 1.5, y0, z0 + level), (x1 - 1.5, y1, z1), PALE_TIPS))            # empty part
        if level > 0:
            boxes.append(render.box((x0 + 1.5, y0, z0), (x1 - 1.5, y1, z0 + level), (120, 60, 30)))   # liquid
    return boxes


def columns_check(fill_mm, **picture):
    positions = head_at(8, lift=45.0)
    current = render.render(SIDE_ON, tips_with_liquid(positions, fill_mm), **picture)
    return checks.check_tip_columns(camera="side", matrix=SIDE_ON.matrix.tolist(), current=current,
                                    columns=tip_columns(positions),
                                    exclude_boxes=vision_scene.head_boxes(positions, HEAD))


def test_tips_that_all_hold_the_same_look_uniform_through_noise_and_dimmer_light():
    for picture in ({}, {"noise": 3.0}, {"brightness": 0.8, "noise": 3.0}):
        finding = columns_check([20.0] * 12, **picture)
        assert finding["observed"] == "uniform" and finding["verdict"] == "ok", (picture, finding["reason"])
        assert finding["columns_seen"] >= 8 and finding["odd_columns"] == []
    assert columns_check([0.0] * 12)["verdict"] == "ok"                 # all empty is also uniform


def test_a_column_that_drew_short_is_the_odd_one_out_and_is_named():
    fill = [20.0] * 12
    fill[4] = 4.0                                                       # the fifth column drew almost nothing
    finding = columns_check(fill, noise=3.0)
    assert finding["observed"] == "odd_one_out" and finding["verdict"] == "mismatch"
    assert finding["odd_columns"] == [4] and "column 5 does not look like" in finding["reason"]
    # Seen at an angle, a column's neighbour shows through beside it, so the column next to
    # the odd one can be named as well. The odd one is always among those named.
    empty = [20.0] * 12
    empty[9] = 0.0
    named = columns_check(empty)["odd_columns"]
    assert 9 in named and all(abs(column - 9) <= 1 for column in named)


def test_a_fault_common_to_every_column_cannot_be_seen_this_way():
    """Pinned so the limit is not forgotten: comparing tips with each other says nothing if they are all wrong."""
    assert columns_check([4.0] * 12)["verdict"] == "ok"


def test_with_too_few_columns_in_view_or_no_light_there_is_no_answer():
    positions = head_at(8, lift=45.0)
    picture = render.render(SIDE_ON, tips_with_liquid(positions, [20.0] * 12))
    few = checks.check_tip_columns(camera="side", matrix=SIDE_ON.matrix.tolist(), current=picture,
                                   columns=tip_columns(positions)[:3])
    assert few["verdict"] == "unknown" and "too few columns" in few["reason"]
    dark = (picture.astype(float) * 0.04).astype(np.uint8)
    unlit = checks.check_tip_columns(camera="side", matrix=SIDE_ON.matrix.tolist(), current=dark,
                                     columns=tip_columns(positions))
    assert unlit["verdict"] == "unknown"
