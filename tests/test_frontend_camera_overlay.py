"""The expected deck drawn over a camera picture, and the page for calibrating a camera.

The overlay's arithmetic is in ``frontend/src/camera-overlay.js``. It must
give the same answers as the server's ``projection`` and ``vision_scene``
modules, so both are run here on the same inputs. Skips without Node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pybravo.vision import projection
from pybravo.web import vision_scene
from tests.test_vision_pose import SIDE

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "frontend" / "src" / "camera-overlay.js"
PAGE = ROOT / "frontend" / "vision_calibration.html"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

MATRIX = SIDE.matrix.tolist()
BOXES = [
    {"id": "deck/1", "kind": "pad", "label": "Position 1", "lower_mm": [-7.12, -3.97, -175.08],
     "upper_mm": [126.10, 86.96, -140.0]},
    {"id": "labware/1/0", "kind": "labware", "label": "Plate", "lower_mm": [-4.38, -1.24, -140.0],
     "upper_mm": [123.38, 84.24, -125.6]},
    {"id": "behind", "kind": "labware", "label": "Behind the camera", "lower_mm": [150.0, -900.0, -100.0],
     "upper_mm": [250.0, -300.0, 0.0]},
]


def _overlay(expression: str, data=None):
    script = (
        f"import * as overlay from {json.dumps(MODULE.as_uri())};\n"
        "const data = JSON.parse(process.argv[1]);\n"
        f"console.log(JSON.stringify({expression}));"
    )
    result = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(data)],
                            capture_output=True, text=True, timeout=30, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_node
def test_the_page_projects_points_exactly_as_the_server_does():
    points = [[0.0, 0.0, -140.0], [126.1, 86.96, -125.0], [300.0, 250.0, -20.0]]
    ours = _overlay("data.points.map((point) => overlay.projectPoint(data.matrix, point))",
                    {"matrix": MATRIX, "points": points})
    for point, got in zip(points, ours, strict=True):
        assert got == pytest.approx(list(projection.project_point(MATRIX, point)), abs=1e-6)
    behind = (SIDE.position - 50.0 * SIDE.view_direction).tolist()
    assert _overlay("overlay.projectPoint(data.matrix, data.point)", {"matrix": MATRIX, "point": behind}) is None


@needs_node
def test_a_box_becomes_twelve_lines_between_the_same_corners_the_server_finds():
    box = BOXES[0]
    drawn = _overlay("overlay.projectBox(data.matrix, data.lower, data.upper)",
                     {"matrix": MATRIX, "lower": box["lower_mm"], "upper": box["upper_mm"]})
    server = projection.project_box(MATRIX, box["lower_mm"], box["upper_mm"])
    assert len(drawn["edges"]) == 12
    for got, expected in zip(drawn["corners"], server["corners"], strict=True):
        assert got == pytest.approx(list(expected), abs=1e-6)
    assert drawn["depth"] == pytest.approx(server["depth"])
    first = drawn["edges"][0]
    assert first == pytest.approx([*server["corners"][0], *server["corners"][1]], abs=1e-6)
    assert _overlay("overlay.BOX_EDGES") == [list(edge) for edge in projection.BOX_EDGES]


@needs_node
def test_boxes_behind_the_camera_are_left_out_and_the_nearest_is_drawn_last():
    shapes = _overlay("overlay.overlayShapes(data.matrix, data.boxes)", {"matrix": MATRIX, "boxes": BOXES})
    assert sorted(shape["id"] for shape in shapes) == ["deck/1", "labware/1/0"]
    depths = [shape["depth"] for shape in shapes]
    assert depths == sorted(depths, reverse=True)
    assert _overlay("overlay.overlayShapes(data.matrix, null)", {"matrix": MATRIX}) == []


@needs_node
def test_the_page_places_the_head_exactly_as_the_server_does():
    cases = [
        ({"X": 100.0, "Y": 40.0, "Z": 120.0},
         {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": 50.0, "tips_on": False,
          "attached_tip_length_mm": None}),
        ({"X": 12.5, "Y": 7.25, "Z": 88.0},
         {"rows": 16, "cols": 24, "pitch_mm": 4.5, "teach_tip_length_mm": 46.5, "tips_on": True,
          "attached_tip_length_mm": 39.0}),
        ({"X": 1.0, "Y": 2.0, "Z": 3.0}, {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": None}),
        ({"X": 1.0, "Y": 2.0}, {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": 50.0}),
    ]
    for positions, head in cases:
        ours = _overlay("overlay.headBoxes(data.positions, data.head)", {"positions": positions, "head": head})
        assert ours == vision_scene.head_boxes(positions, head), (positions, head)
    assert _overlay("overlay.headBoxes(null, null)") == []


@needs_node
def test_the_head_point_offered_for_calibration_is_the_tip_end_or_the_barrel_end():
    head = {"rows": 8, "cols": 12, "pitch_mm": 9.0, "teach_tip_length_mm": 50.0, "tips_on": False}
    positions = {"X": 100.0, "Y": 40.0, "Z": 120.0}
    assert _overlay("overlay.headReferencePoint(data.positions, data.head)", {"positions": positions, "head": head}) == {
        "label": "Head, end of the A1 barrel", "world": [100.0, 40.0, -70.0]}
    with_tips = {**head, "tips_on": True, "attached_tip_length_mm": 39.0}
    assert _overlay("overlay.headReferencePoint(data.positions, data.head)",
                    {"positions": positions, "head": with_tips}) == {
        "label": "Head, end of the A1 tip", "world": [100.0, 40.0, -109.0]}
    assert _overlay("overlay.headReferencePoint(data.positions, data.head)",
                    {"positions": positions, "head": {**head, "teach_tip_length_mm": None}}) is None


def test_the_calibration_page_has_the_marking_tools_and_loads_the_overlay():
    page = PAGE.read_text(encoding="utf-8")
    for needed in ('id="pose-stage"', 'id="pose-point"', 'id="btn-pose-solve"', 'id="btn-pose-save" disabled',
                   'id="cameras-overlay-toggle"', "/static/src/camera-overlay.js?v="):
        assert needed in page, needed
    # A stopped camera must not hand over an old picture to calibrate against.
    assert "frame?max_stale_ms=5000" in page
    # A poor fit cannot be saved from the page, and forgetting a position asks first.
    assert "el('btn-pose-save').disabled = pose.solved.quality === 'poor';" in page
    assert "window.confirm('Forget the saved position" in page


@needs_node
def test_the_calibration_page_scripts_are_valid_javascript(tmp_path):
    page = PAGE.read_text(encoding="utf-8")
    scripts = re.findall(r'<script(?: type="module")?>([\s\S]*?)</script>', page)
    assert len(scripts) == 3                       # the page's own, the camera position card's, the tip view card's
    for index, script in enumerate(scripts):
        target = tmp_path / f"script-{index}.mjs"
        target.write_text(script, encoding="utf-8")
        result = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr


def test_the_live_view_offers_a_frame_for_overlays():
    view = (ROOT / "frontend" / "src" / "camera-view.js").read_text(encoding="utf-8")
    assert "get frame()" in view and "container.replaceChildren(frame, status);" in view
