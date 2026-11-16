"""The Tip View card on the camera calibration page: what it asks for and how it words the answer.

The logic is in ``frontend/src/tip-view.js`` and is run here under Node on
the kind of answer the server gives. Skips without Node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "frontend" / "src" / "tip-view.js"
PAGE = ROOT / "frontend" / "vision_calibration.html"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

SAVED = {"count": 16, "pitch_mm": 4.5, "found_in": "the camera's larger still", "saved_at": 1000.0,
         "view": {"tilt_deg": -1.3, "fan_deg": 19.2, "px_per_mm": 14.67, "end_row": 200.4}}


def _tips(expression: str, data=None):
    script = (
        f"import * as tips from {json.dumps(MODULE.as_uri())};\n"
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


@needs_node
def test_the_rows_offered_are_the_heads_short_and_long_rows_and_match_what_is_typed():
    rows = _tips("tips.TIP_ROWS")
    assert {(row["count"], row["pitch_mm"]) for row in rows} == {(16, 4.5), (24, 4.5), (8, 9), (12, 9)}
    assert _tips("tips.rowFor('16', '4.5').id") == "384-short" and _tips("tips.rowFor(8, 9).id") == "96-short"
    assert _tips("tips.rowFor(10, 4.5)") is None and _tips("tips.rowFor(16, 4.6)") is None


@needs_node
def test_what_is_typed_becomes_a_request_or_a_sentence_saying_what_is_wrong():
    assert _tips("tips.tipRequest(' 16 ', '4.5')") == {"count": 16, "pitch_mm": 4.5}
    assert _tips("tips.tipRequest(8, 9)") == {"count": 8, "pitch_mm": 9}
    for count, pitch, words in (("2", "4.5", "whole number from 3 to 48"), ("16.5", "4.5", "whole number"),
                                ("", "4.5", "whole number"), ("sixteen", "4.5", "whole number"),
                                ("16", "0", "from 1 to 40 mm"), ("16", "many", "from 1 to 40 mm"), ("16", "55", "from 1 to 40 mm")):
        with pytest.raises(ValueError, match=words):
            _tips("tips.tipRequest(data[0], data[1])", [count, pitch])


@needs_node
def test_a_saved_view_is_described_in_a_sentence_and_so_is_having_none():
    told = _tips("tips.describeSaved(data, 1000 + 600)", SAVED)
    assert told.startswith("16 tips, 4.5 mm apart, found in the camera's larger still 10 minutes ago.")
    assert "1.3° slope" in told and "fanned out by 19.2°" in told and "14.7 pixels to the millimetre" in told
    assert _tips("tips.describeSaved(null)") == "No tip view is saved for this camera and these tips."
    assert _tips("tips.describeSaved({count: 16})") == "No tip view is saved for this camera and these tips."
    assert _tips("data.map(tips.ageText)", [5, 600, 7200, 200000, -4]) == [
        " just now", " 10 minutes ago", " 2 hours ago", " 2 days ago", ""]


@needs_node
def test_the_answer_to_finding_the_tips_is_worded_for_each_way_it_can_go():
    found = _tips("tips.describeFind(data)", {"found": True, "saved": True, "tip_view": SAVED,
                                               "messages": ["The ends of 14 of the 16 tips were plain to see."]})
    assert found == {"ok": True, "headline": "Tips found and the view saved.",
                     "lines": ["The ends of 14 of the 16 tips were plain to see."]}
    assert _tips("tips.describeFind(data).headline", {"found": True, "saved": False}) == "Tips found; nothing was saved."
    missed = _tips("tips.describeFind(data)", {"found": False, "problem": "No row of 16 evenly spaced tips was found.",
                                                "tip_view": SAVED, "messages": []})
    assert missed["ok"] is False and "still in use" in missed["headline"]
    assert missed["lines"] == ["No row of 16 evenly spaced tips was found."]
    first_time = _tips("tips.describeFind(data)", {"found": False, "problem": "", "tip_view": None})
    assert first_time["headline"] == "The tips were not found." and first_time["lines"] == ["No reason was given."]


@needs_node
def test_the_straightened_picture_is_asked_for_at_a_fresh_address_each_time():
    assert _tips("tips.framePath('side cam', '', true, 7)") == "/api/vision/cameras/side%20cam/tip-view/frame?lines=true&t=7"
    assert _tips("tips.framePath('side', null, false, 8)") == "/api/vision/cameras/side/tip-view/frame?lines=false&t=8"
    assert _tips("tips.framePath('side', 'st_30ul', true, 9)") == (
        "/api/vision/cameras/side/tip-view/frame?tip_id=st_30ul&lines=true&t=9")


@needs_node
def test_every_kind_of_tip_in_the_tip_list_can_be_chosen_and_says_whether_it_has_a_view():
    tip_list = [{"tip_id": "st_10ul", "label": "10 uL"}, {"tip_id": "st_30ul", "label": "30 uL"},
                {"tip_id": "st_70ul"}, {"tip_id": "st_10ul", "label": "listed twice"}, {"label": "no id"}, None]
    choices = _tips("tips.tipChoices(data[0], data[1])", [tip_list, ["st_30ul", "any", "gone_from_the_list"]])
    assert choices == [
        {"id": "", "label": "Tips of any kind (view saved)", "saved": True},
        {"id": "st_10ul", "label": "10 uL", "saved": False},
        {"id": "st_30ul", "label": "30 uL (view saved)", "saved": True},
        {"id": "st_70ul", "label": "st_70ul", "saved": False},
        # A view kept for a tip that has since left the tip list can still be chosen, to see it or forget it.
        {"id": "gone_from_the_list", "label": "gone_from_the_list (view saved)", "saved": True}]
    # With no tip list at all a view can still be kept, for tips of no stated kind.
    assert _tips("tips.tipChoices(null, null)") == [{"id": "", "label": "Tips of any kind", "saved": False}]
    # The kind shown first is the one a view was last saved for.
    assert _tips("tips.firstChoice(['st_30ul', 'any'])") == "st_30ul"
    assert _tips("tips.firstChoice(['any', 'st_30ul'])") == "" and _tips("tips.firstChoice([])") == ""
    assert _tips("tips.viewPath('side cam', '')") == "/api/vision/cameras/side%20cam/tip-view"
    assert _tips("tips.viewPath('side', 'st_30ul')") == "/api/vision/cameras/side/tip-view?tip_id=st_30ul"


def test_the_page_has_the_card_and_loads_the_module():
    page = PAGE.read_text(encoding="utf-8")
    for needed in ('id="tip-view-card"', 'id="tip-view-camera"', 'id="tip-view-tips"', 'id="tip-view-count"', 'id="tip-view-pitch"',
                   'id="btn-tip-view-find"', 'id="btn-tip-view-forget"', 'id="tip-view-image"',
                   "from '/static/src/tip-view.js"):
        assert needed in page, needed
    assert "Nothing moves." in page                                      # and says that finding the tips moves nothing
    # Every name the page takes from the module is one the module gives.
    module = MODULE.read_text(encoding="utf-8")
    line = next(line for line in page.splitlines() if "/static/src/tip-view.js" in line)
    for name in line.split("{")[1].split("}")[0].split(","):
        assert f"export function {name.strip()}(" in module or f"export const {name.strip()} " in module, name
