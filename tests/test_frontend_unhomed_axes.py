"""Axes that have no real position yet are not shown or drawn as if they had one.

A Bravo that has not been homed since it was switched on reports zero travel
for an axis, which the server turns into that axis's lower limit. The control
panel must not present that as a position. The functions are cut out of
``frontend/src/main.js`` and run under Node; the tests skip without it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pybravo.state_machine import tasks

ROOT = Path(__file__).resolve().parents[1]
MAIN_JS = ROOT / "frontend" / "src" / "main.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

# What the server reported for a connected Darwin Bravo that had been switched
# off and on again: every axis but X sits exactly on its hardware minimum.
UNHOMED = {
    "connected": True, "controller_type": "darwin_native", "initialized": False, "homed_axes": [],
    "positions": {"X": -52.9636, "Y": -43.4, "Z": -50.0, "W": -14.197, "G": -7.583, "Zg": -74.5},
    "telemetry": {
        "X": {"hardware_minimum": -118.375}, "Y": {"hardware_minimum": -43.4}, "Z": {"hardware_minimum": -50.0},
        "W": {"hardware_minimum": -14.197}, "G": {"hardware_minimum": -7.583}, "Zg": {"hardware_minimum": -74.5},
    },
}


def _panel(expression: str, data=None):
    source = MAIN_JS.read_text(encoding="utf-8")
    pieces = []
    for name in ("UNHOMED_REST_POSE", "UNHOMED_CONTROLLERS"):
        match = re.search(rf"const {name} = [^\n]*;", source)
        assert match, f"{name} not found in main.js"
        pieces.append(match.group(0))
    for name in ("unhomedAxes", "drawnPosition", "unhomedNoteText"):
        match = re.search(rf"function {name}\([^)]*\) \{{[\s\S]*?\n\}}", source)
        assert match, f"{name} not found in main.js"
        pieces.append(match.group(0))
    script = "\n".join(pieces) + (
        "\nconst data = JSON.parse(process.argv[1]);\n"
        f"console.log(JSON.stringify({expression}));"
    )
    result = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(data)],
                            capture_output=True, text=True, timeout=30, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_axes_reporting_their_lower_limit_before_initialize_are_unhomed():
    assert _panel("unhomedAxes(data)", UNHOMED) == ["Y", "Z", "W", "G", "Zg"]


def test_nothing_is_marked_once_initialized_or_for_an_axis_homed_this_session():
    assert _panel("unhomedAxes(data)", {**UNHOMED, "initialized": True}) == []
    # Initialize homes the axes one at a time: each stops being marked as soon as it is homed.
    partly = {**UNHOMED, "homed_axes": ["Z", "G"],
              "positions": {**UNHOMED["positions"], "Z": 0.0, "G": 0.0}}
    assert _panel("unhomedAxes(data)", partly) == ["Y", "W", "Zg"]
    # A real position that is merely low is not mistaken for an unhomed one.
    low = {**UNHOMED, "positions": {**UNHOMED["positions"], "Zg": -74.43}}
    assert "Zg" not in _panel("unhomedAxes(data)", low)


def test_other_instruments_simulation_and_a_disconnected_server_are_left_alone():
    for change in ({"controller_type": "simulation"}, {"controller_type": "agile_7612"}, {"connected": False},
                   {"telemetry": {}}, {"positions": {}}):
        assert _panel("unhomedAxes(data)", {**UNHOMED, **change}) == [], change
    assert _panel("unhomedAxes(data)", None) == []


def test_an_unhomed_gripper_is_drawn_in_its_nest_not_inside_the_head():
    positions = UNHOMED["positions"]
    unhomed = ["Y", "Z", "W", "G", "Zg"]
    drawn = _panel("Object.fromEntries(Object.keys(data.positions).map("
                   "(axis) => [axis, drawnPosition(axis, data.positions, data.unhomed)]))",
                   {"positions": positions, "unhomed": unhomed})
    assert drawn == {"X": -52.9636, "Y": -43.4, "Z": 0, "W": 0, "G": 0, "Zg": -20}
    # With nothing unhomed, every axis is drawn where it reports.
    assert _panel("Object.fromEntries(Object.keys(data.positions).map("
                  "(axis) => [axis, drawnPosition(axis, data.positions, [])]))",
                  {"positions": positions}) == positions


def test_the_resting_gripper_height_is_the_one_initialize_parks_it_at():
    assert _panel("UNHOMED_REST_POSE.Zg") == tasks._GRIPPER_RECESS_DEPTH


def test_the_view_says_it_is_not_showing_the_real_position():
    note = _panel("unhomedNoteText(data)", ["Y", "Z", "W", "G", "Zg"])
    assert note.startswith("Not homed: Y, Z, W, G, Zg have no real position yet.")
    assert "resting pose, not where the instrument is" in note and "Initialize" in note
    assert _panel("unhomedNoteText(data)", ["Zg"]).startswith("Not homed: Zg has no real position yet.")
    assert _panel("unhomedNoteText(data)", []) == ""


def test_the_readouts_and_the_3d_view_both_use_the_check():
    source = MAIN_JS.read_text(encoding="utf-8")
    update = source.split("function updateRobotState(data) {", 1)[1][:2500]
    assert "state.unhomedAxes = unhomedAxes(data);" in update and "'not homed'" in update
    assert "drawnPosition(axis, state.positions, state.unhomedAxes)" in source
