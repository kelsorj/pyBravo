"""The run pictures in the web UI: the Runs page and the Designer's strip.

The data handling lives in ``frontend/src/run-evidence.js`` and is run here
under Node against events shaped exactly as the server records them. These
tests skip when Node is unavailable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pybravo.web import server

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "frontend" / "src" / "run-evidence.js"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def _evidence(expression: str, data=None):
    script = (
        f"import * as evidence from {json.dumps(MODULE.as_uri())};\n"
        f"const data = JSON.parse(process.argv[1]);\n"
        f"console.log(JSON.stringify({expression}));"
    )
    result = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(data)],
                            capture_output=True, text=True, timeout=30, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


EVENTS = [
    {"type": "workflow:start", "run_seq": 1, "run_time": 100.0},
    {"type": "workflow:node_start", "run_seq": 2, "run_time": 100.5, "node_id": 3, "task_name": "tips/TipsOn"},
    {"type": "workflow:evidence", "run_seq": 3, "run_time": 100.7, "kind": "snapshot", "phase": "start",
     "camera": "side", "node_id": 3, "for_seq": 2, "file": "frames/000002-side.jpg", "offset_ms": 31},
    {"type": "engine:step_error", "run_seq": 4, "run_time": 103.0, "task": "Tips On", "step": "press",
     "error": "Tip pickup force not reached"},
    {"type": "workflow:evidence", "run_seq": 5, "run_time": 103.2, "kind": "snapshot", "phase": "incident",
     "camera": "side", "for_seq": 4, "file": "frames/000004-side.jpg", "offset_ms": 12},
    {"type": "engine:error_action", "run_seq": 6, "run_time": 109.0, "task": "Tips On", "step": "press",
     "action": "retry"},
    {"type": "workflow:node_complete", "run_seq": 7, "run_time": 112.0, "node_id": 3, "status": "ok"},
    {"type": "workflow:evidence", "run_seq": 8, "run_time": 112.2, "kind": "snapshot", "phase": "end",
     "camera": "side", "node_id": 3, "for_seq": 7, "file": "frames/000007-side.jpg", "offset_ms": 40},
    {"type": "workflow:evidence", "run_seq": 9, "run_time": 113.6, "kind": "clip", "camera": "side",
     "for_seq": 4, "file": "clips/000004/side/index.json", "frames": 412, "incident_at": 103.0},
    {"type": "workflow:node_start", "run_seq": 10, "run_time": 113.0, "node_id": 4, "task_name": "liquid/Aspirate"},
    {"type": "workflow:evidence_gap", "run_seq": 11, "run_time": 113.4, "camera": "side", "reason": "timed out"},
    {"type": "workflow:task_aborted", "run_seq": 12, "run_time": 115.0, "node_id": 4, "error": "Aborted by operator"},
    {"type": "workflow:evidence_resumed", "run_seq": 13, "run_time": 118.4, "camera": "side"},
    {"type": "workflow:complete", "run_seq": 14, "run_time": 119.0, "status": "aborted"},
]


@needs_node
def test_events_become_steps_with_their_pictures_failures_and_clips():
    view = _evidence("evidence.stepsFromEvents(data)", EVENTS)
    assert [(step["nodeId"], step["taskName"], step["status"]) for step in view["steps"]] == [
        (3, "tips/TipsOn", "ok"), (4, "liquid/Aspirate", "failed")]
    tips = view["steps"][0]
    assert [(picture["phase"], picture["file"]) for picture in tips["pictures"]] == [
        ("start", "frames/000002-side.jpg"), ("incident", "frames/000004-side.jpg"), ("end", "frames/000007-side.jpg")]
    assert tips["incidents"] == [{"seq": 4, "time": 103.0, "task": "Tips On", "step": "press",
                                  "error": "Tip pickup force not reached", "action": "retry"}]
    assert tips["clips"] == [{"camera": "side", "file": "clips/000004/side/index.json", "frames": 412,
                              "incidentAt": 103.0, "forSeq": 4}]
    assert tips["endTime"] - tips["startTime"] == pytest.approx(11.5)
    assert view["steps"][1]["error"] == "Aborted by operator"
    assert view["gaps"] == [{"camera": "side", "reason": "timed out", "from": 113.4, "to": 118.4}]
    assert view["started"] == 100.0 and view["ended"] == 119.0 and view["error"] is None


@needs_node
def test_a_run_that_stops_on_an_error_or_has_nothing_in_it_is_still_readable():
    stopped = _evidence("evidence.stepsFromEvents(data)", EVENTS[:2] + [
        {"type": "workflow:error", "run_seq": 3, "run_time": 101.0, "error": "Tip inventory no longer matches"}])
    assert stopped["error"] == "Tip inventory no longer matches"
    assert stopped["steps"][0]["status"] == "failed" and stopped["steps"][0]["error"] == stopped["error"]
    for nothing in ([], None):
        assert _evidence("evidence.stepsFromEvents(data)", nothing) == {
            "steps": [], "gaps": [], "loose": [], "error": None, "started": None, "ended": None}
    # A clip with no step to belong to is kept, not dropped.
    loose = _evidence("evidence.stepsFromEvents(data)", [EVENTS[8]])
    assert loose["loose"][0]["file"] == "clips/000004/side/index.json"


@needs_node
def test_file_addresses_labels_and_run_descriptions():
    assert _evidence("[evidence.runFileUrl('http://bravo:8000', '20261114-150200-ab12', 'clips/000004/side/index.json'),"
                     " evidence.runFileUrl('', 'r 1', 'frames/a b.jpg')]") == [
        "http://bravo:8000/api/runs/20261114-150200-ab12/files/clips/000004/side/index.json",
        "/api/runs/r%201/files/frames/a%20b.jpg",
    ]
    assert _evidence("[0, 7.4, 205, 3723, -5, 'x'].map(evidence.formatClock)") == [
        "0:00", "0:07", "3:25", "1:02:03", "0:00", "0:00"]
    assert _evidence("['liquid/Aspirate', 'flow/End', 'Custom', '', null].map(evidence.taskLabel)") == [
        "Aspirate", "End of run", "Custom", "Step", "Step"]
    assert _evidence("[evidence.pictureLabel('liquid/Aspirate', 'start'), evidence.pictureLabel('tips/TipsOn', 'incident'),"
                     " evidence.pictureLabel('flow/End', 'start')]") == [
        "Aspirate · Start", "TipsOn · At the failure", "End of run"]
    assert _evidence("[31, -250, 1500, -2040, 0].map(evidence.describeOffset)") == [
        "+31 ms", "−250 ms", "+1.5 s", "−2.0 s", "+0 ms"]
    assert _evidence("data.map(evidence.describeRun)", [
        {"mode": "simulate", "status": "completed", "started_at": 100, "ended_at": 164,
         "evidence": {"snapshots": 12, "clips": 0}},
        {"mode": "execute", "status": "error", "started_at": 100, "ended_at": 305,
         "evidence": {"snapshots": 1, "clips": 1}},
        {"mode": "execute", "status": "running", "started_at": 100, "ended_at": None},
    ]) == [
        "Simulation · Completed · 1:04 · 12 pictures",
        "On the instrument · Stopped on an error · 3:25 · 1 picture · 1 clip",
        "On the instrument · Running",
    ]


@needs_node
def test_the_page_asks_only_for_the_events_it_shows():
    wanted = _evidence("evidence.VIEW_EVENT_TYPES")
    assert "workflow:positions" not in wanted and "workflow:vars_update" not in wanted
    for needed in ("workflow:node_start", "workflow:evidence", "engine:step_error", "workflow:evidence_gap"):
        assert needed in wanted


def test_runs_page_is_served_and_linked_from_the_control_panel():
    page = (ROOT / "frontend" / "runs.html").read_text(encoding="utf-8")
    assert "/static/src/run-evidence.js?v=" in page and 'id="run-list"' in page
    assert "This cannot be undone" in page                       # deleting a run asks first
    assert 'href="/runs"' in (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert any(getattr(route, "path", None) == "/runs" for route in server.app.routes)


@needs_node
def test_runs_page_script_is_valid_javascript(tmp_path):
    page = (ROOT / "frontend" / "runs.html").read_text(encoding="utf-8")
    script = page.split('<script type="module">', 1)[1].rsplit("</script>", 1)[0]
    target = tmp_path / "runs-page.mjs"
    target.write_text(script, encoding="utf-8")
    result = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_designer_shows_run_pictures_under_the_scrubber_and_in_the_operator_prompt():
    designer = (ROOT / "frontend" / "designer.html").read_text(encoding="utf-8")
    assert "import { createEvidenceStrip } from '/static/src/run-evidence.js?v=" in designer
    assert designer.index('id="scrubber-container"') < designer.index('id="evidence-strip"')
    assert 'id="task-prompt-picture"' in designer and "It is not live." in designer
    # Every workflow event reaches the strip, and picture announcements go no further:
    # the run panel and its timeline are untouched by them.
    socket = designer.split("workflowWs.onmessage = (event) => {", 1)[1][:900]
    assert socket.index("noteRunEvidence(data);") < socket.index("handleWorkflowEvent(data);")
    assert "if (!data.type.startsWith('workflow:evidence'))" in socket
    handler = designer.split("function handleWorkflowEvent(data) {", 1)[1].split("\n}\n", 1)[0]
    assert "evidence" not in handler.lower()
