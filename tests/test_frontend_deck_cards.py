"""The deck cards on the camera calibration page: marks, outlines, rows and what is typed about them.

The logic is in ``frontend/src/deck-cards.js`` and is run here under Node on
the kind of answer the server gives. Skips without Node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "frontend" / "src" / "deck-cards.js"
PAGE = ROOT / "frontend" / "vision_calibration.html"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def _cards(expression: str, data=None):
    script = (
        f"import * as cards from {json.dumps(MODULE.as_uri())};\n"
        "const data = JSON.parse(process.argv[1]);\n"
        "let answer;\n"
        f"try {{ answer = {{ value: {expression} }}; }} catch (error) {{ answer = {{ error: error.message }}; }}\n"
        "console.log(JSON.stringify(answer));"
    )
    result = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(data)],
                            capture_output=True, text=True, timeout=30, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    if "error" in answer:
        raise ValueError(answer["error"])
    return answer["value"]


def square(x, y, size=10.0):
    return [[x, y], [x + size, y], [x + size, y + size], [x, y + size]]


def points_for(card, marker, x, y, error=0.5):
    return [{"label": f"Card {card}, marker {marker}, corner {index + 1}", "world": [float(index), 0.0, -140.0],
             "pixel": corner, "card": card, "marker": marker, "error_px": error}
            for index, corner in enumerate(square(x, y))]


# Card 3 read with its position marker and one small marker; card 4 read and left out; a standing marker for 5.
POINTS = points_for(3, 3, 100.0, 100.0) + points_for(3, 31, 150.0, 100.0, error=0.7)
READ = {
    "points": POINTS,
    "markers": [
        {"id": 3, "position": 3, "role": "position", "corners": square(100.0, 100.0)},
        {"id": 31, "position": 3, "role": "small-1", "corners": square(150.0, 100.0)},
        {"id": 40, "position": 4, "role": "small-0", "corners": square(300.0, 100.0)},
        {"id": 4, "position": 4, "role": "position", "corners": square(330.0, 100.0)},
        {"id": 56, "position": 5, "role": "standing-front", "corners": square(500.0, 100.0)},
    ],
    "cards": [
        {"position": 3, "markers_read": 2, "markers_used": 2, "used": True, "error_px": 0.6, "note": ""},
        {"position": 4, "markers_read": 2, "markers_used": 0, "used": False, "error_px": None,
         "note": "it is turned round. The black corner goes to the back left."},
    ],
    "standing": [5],
}


@needs_node
def test_each_corner_the_server_used_becomes_a_mark_the_page_can_solve_and_save():
    marks = _cards("cards.cardMarks(data)", POINTS)
    assert len(marks) == 8 and len({mark["id"] for mark in marks}) == 8
    for mark, point in zip(marks, POINTS, strict=True):
        assert (mark["label"], mark["world"], mark["pixel"]) == (point["label"], point["world"], point["pixel"])
        assert (mark["card"], mark["marker"]) == (point["card"], point["marker"])
    assert _cards("cards.cardMarks(null)") == []


@needs_node
def test_every_marker_read_is_outlined_and_coloured_by_what_became_of_it():
    expression = "cards.markerOutlines(cards.cardMarks(data.points), data.solved, data.markers)"
    outlines = {outline["marker"]: outline for outline in _cards(expression, {**READ, "solved": POINTS})}
    assert sorted(outlines) == [3, 4, 31, 40, 56]
    assert outlines[3]["state"] == "good" and outlines[3]["corners"] == square(100.0, 100.0)
    assert outlines[40]["state"] == "unused" and outlines[4]["state"] == "unused"       # read, left out
    assert outlines[56]["state"] == "standing" and outlines[56]["caption"] == "Standing 5"
    # One caption per card, on its large marker when that was read.
    assert outlines[3]["caption"] == "Card 3" and outlines[31]["caption"] == ""
    assert outlines[4]["caption"] == "Card 4" and outlines[40]["caption"] == ""

    # Before a solve nothing is known about how far out a marker is.
    waiting = {outline["marker"]: outline["state"] for outline in _cards(expression, {**READ, "solved": None})}
    assert waiting[3] == "pending" and waiting[31] == "pending" and waiting[40] == "unused"

    # A marker one of whose corners is far from where the fit puts it is shown as out.
    solved = [dict(point) for point in POINTS]
    solved[5]["error_px"] = 9.0
    after = {outline["marker"]: outline["state"] for outline in _cards(expression, {**READ, "solved": solved})}
    assert after[3] == "good" and after[31] == "out"


@needs_node
def test_hand_marked_points_are_not_outlined_and_do_not_shift_the_cards_errors():
    by_hand = {"id": "deck/1/back-left", "label": "Pad corner", "world": [0.0, 0.0, 0.0], "pixel": [5.0, 5.0]}
    solved = [{"error_px": 20.0}] + POINTS
    outlines = _cards("cards.markerOutlines([data.hand, ...cards.cardMarks(data.points)], data.solved, [])",
                      {"hand": by_hand, "points": POINTS, "solved": solved})
    assert [outline["marker"] for outline in outlines] == [3, 31]
    assert all(outline["state"] == "good" for outline in outlines)       # the 20 px belongs to the hand-marked point


@needs_node
def test_the_list_beside_the_picture_gives_one_row_a_card_and_says_what_was_left_out():
    expression = "cards.cardRows(data.cards, data.standing, cards.cardMarks(data.points), data.solved)"
    rows = _cards(expression, {**READ, "solved": POINTS})
    assert [row["text"] for row in rows] == [
        "Card 3: 2 markers, 0.6 px out",
        "Card 4: left out, it is turned round. The black corner goes to the back left.",
        "Standing marker for position 5: seen, not measured from",
    ]
    assert [row["state"] for row in rows] == ["good", "unused", "standing"]
    assert _cards(expression, {**READ, "solved": None})[0] == {"card": 3, "state": "pending", "text": "Card 3: 2 markers"}
    far_out = [{**point, "error_px": 8.0} for point in POINTS]
    assert _cards(expression, {**READ, "solved": far_out})[0]["state"] == "out"
    # A card whose marks have been removed from the page says so.
    removed = _cards("cards.cardRows(data.cards, data.standing, [], null)", READ)
    assert removed[0] == {"card": 3, "state": "unused", "text": "Card 3: taken out"}
    assert _cards("cards.cardRows(null, null, [], null)") == []


@needs_node
def test_remove_last_takes_one_hand_marked_point_or_one_whole_card():
    by_hand = {"id": "head/1", "label": "Head", "world": [0.0, 0.0, 0.0], "pixel": [5.0, 5.0]}
    other_card = points_for(7, 7, 400.0, 300.0)
    data = {"points": POINTS + other_card, "hand": by_hand}
    kept = _cards("cards.withoutLast([...cards.cardMarks(data.points), data.hand])", data)
    assert len(kept) == 12 and all("card" in mark for mark in kept)
    kept = _cards("cards.withoutLast(cards.cardMarks(data.points))", data)
    assert {mark["card"] for mark in kept} == {3} and len(kept) == 8          # all four corners of card 7 go together
    assert _cards("cards.withoutLast([])") == []


@needs_node
def test_cards_stood_on_something_are_typed_as_position_and_height():
    assert _cards("cards.parseRaised(data)", "5=14.4") == {"5": 14.4}
    assert _cards("cards.parseRaised(data)", " 5 = 14.4 ".replace(" = ", "=")) == {"5": 14.4}
    assert _cards("cards.parseRaised(data)", "5=14.4, 9:41;1=0") == {"5": 14.4, "9": 41, "1": 0}
    assert _cards("cards.parseRaised(data)", "") == {} and _cards("cards.parseRaised(null)") == {}
    for wrong in ("5", "12=3", "0=3", "five=3", "5=-2", "5=high", "5=3mm"):
        with pytest.raises(ValueError, match="not a deck position and a height"):
            _cards("cards.parseRaised(data)", wrong)


@needs_node
def test_what_is_said_under_the_picture_after_a_card_read():
    placed = {"card_thickness_mm": 0, "raised_mm": {}}
    said = _cards("cards.describeCardRead(data)", {
        **READ, "calibration": {"quality": "good"}, "placed": placed, "mirrored_picture": False,
        "messages": ["Card 4 is left out: it is turned round. The black corner goes to the back left."]})
    assert said == [
        "From 1 card (3), 2 markers.",
        "Card 4 is left out: it is turned round. The black corner goes to the back left.",
    ]
    nothing = _cards("cards.describeCardRead(data)", {
        "cards": [], "calibration": None, "problem": "No card was read in the picture.", "messages": [],
        "placed": {"card_thickness_mm": 3, "raised_mm": {"5": 14.4, "9": 0}}, "mirrored_picture": True})
    assert nothing == ["No card was read in the picture.",
                       "Cards taken to be 3 mm thick.",
                       "Card 5 taken to be raised 14.4 mm.",
                       "The picture had to be read as a mirror image."]


def test_the_calibration_page_offers_the_card_read_and_keeps_its_rules():
    page = PAGE.read_text(encoding="utf-8")
    for needed in ('id="btn-pose-cards"', 'id="pose-card-thickness"', 'id="pose-card-raised"',
                   'id="pose-cards"', "/static/src/deck-cards.js?v=", "/calibration/cards`"):
        assert needed in page, needed
    # The cards are read in the picture on screen, not in whatever the camera sends next.
    assert "pose.capturedAt = Number(response.headers.get('X-Captured-At')) || null;" in page
    assert "body.at = pose.capturedAt;" in page
    # A read that gives no fit, or a poor one, cannot be saved.
    assert "el('btn-pose-save').disabled = !pose.solved || pose.solved.quality === 'poor';" in page
    # The page says to take the cards off before anything moves.
    assert "Take\n            the cards off the deck before anything moves." in page
