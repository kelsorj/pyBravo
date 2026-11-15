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
