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
            "steps": [], "gaps": [], "checks": [], "loose": [], "error": None, "started": None, "ended": None}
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
    assert "createEvidenceStrip" in designer and "from '/static/src/run-evidence.js?v=" in designer
    assert designer.index('id="scrubber-container"') < designer.index('id="evidence-strip"')
    assert 'id="task-prompt-picture"' in designer and "It is not live." in designer
    # Every workflow event reaches the strip, and picture announcements go no further:
    # the run panel and its timeline are untouched by them.
    socket = designer.split("workflowWs.onmessage = (event) => {", 1)[1][:900]
    assert socket.index("noteRunEvidence(data);") < socket.index("handleWorkflowEvent(data);")
    assert "if (!data.type.startsWith('workflow:evidence') && !data.type.startsWith('workflow:check'))" in socket
    handler = designer.split("function handleWorkflowEvent(data) {", 1)[1].split("\n}\n", 1)[0]
    assert "evidence" not in handler.lower()


# -- camera checks ---------------------------------------------------------------

FINDINGS = [
    {"location": 2, "verdict": "ok", "observed": "occupied", "expected": "occupied", "expected_label": "Plate"},
    {"location": 9, "verdict": "unknown", "observed": "unknown", "reason": "hidden behind position 6"},
    {"location": 5, "verdict": "mismatch", "observed": "occupied", "expected": "empty", "expected_label": ""},
    {"location": 3, "verdict": "mismatch", "observed": "empty", "expected": "occupied", "expected_label": "Tip box"},
]


@needs_node
def test_a_held_check_lists_what_is_wrong_first_and_leaves_out_what_is_fine():
    shown = _evidence("evidence.findingsToShow(data).map(evidence.describeFinding)", FINDINGS)
    assert shown == [
        "Position 3: looks empty. The deck model has Tip box there.",
        "Position 5: something is there. The deck model has nothing in it.",
        "Position 9: could not be checked (hidden behind position 6).",
    ]
    assert _evidence("evidence.findingsToShow(null)") == []


@needs_node
def test_a_finished_check_is_summarised_in_one_line():
    assert _evidence("data.map(evidence.describeCheck)", [
        {"policy": "advise", "summary": {"ok": 7, "mismatch": 1, "unknown": 1}},
        {"policy": "record", "summary": {"ok": 9, "mismatch": 0, "unknown": 0}},
        {"policy": "require", "summary": {"ok": 0, "mismatch": 0, "unknown": 0}},
    ]) == [
        "Camera deck check (advise): 1 not as expected, 1 could not be checked, 7 as expected.",
        "Camera deck check (record): 9 as expected.",
        "Camera deck check (require): nothing was checked.",
    ]


@needs_node
def test_the_policies_offered_are_the_ones_the_server_understands():
    from pybravo.web import camera_checks

    offered = _evidence("evidence.DECK_CHECK_POLICIES")
    assert [policy["value"] for policy in offered] == list(camera_checks.POLICIES)
    default = next(policy for policy in offered if "default" in policy["label"])
    assert default["value"] == camera_checks.DEFAULT_POLICY
    assert "cannot be waved through" in next(p for p in offered if p["value"] == "require")["detail"]


def test_the_designer_holds_on_a_check_and_sets_the_policy_on_the_start_step():
    designer = (ROOT / "frontend" / "designer.html").read_text(encoding="utf-8")
    note = designer.split("function noteRunEvidence(data) {", 1)[1].split("\n}\n", 1)[0]
    assert "data.type === 'workflow:check_hold'" in note and "showCheckHold(" in note
    # Stopping the run from the dialog is a cancel, never an empty "continue".
    assert "cancelled: choice === 'abort'" in note
    assert "if (node.type === 'flow/Start' && typeof renderStartChecksCard === 'function') {" in designer
    assert "renderStartChecksCard(body, node);" in designer
    card = designer.split("function renderStartChecksCard(body, node) {", 1)[1].split("\n}\n", 1)[0]
    assert "node.properties.deck_check = select.value;" in card and "markActiveDirty();" in card


def test_the_hold_dialog_only_offers_what_the_server_offers():
    module = MODULE.read_text(encoding="utf-8")
    dialog = module.split("export function showCheckHold(", 1)[1]
    assert "for (const choice of event.choices || ['retry', 'abort'])" in dialog
    assert "Not live" in dialog


@needs_node
def test_a_run_record_shows_each_check_what_it_decided_and_whether_it_was_run_anyway():
    events = [
        {"type": "workflow:start", "run_seq": 1, "run_time": 10.0},
        {"type": "workflow:check", "run_seq": 2, "run_time": 10.5, "check": "deck", "policy": "advise",
         "decision": "hold", "attempt": 1, "summary": {"ok": 8, "mismatch": 1, "unknown": 0},
         "findings": FINDINGS, "pictures": [{"camera": "top", "file": "checks/0001-top.jpg"}]},
        {"type": "workflow:check_override", "run_seq": 3, "run_time": 20.0, "check": "deck", "policy": "advise"},
        {"type": "workflow:node_start", "run_seq": 4, "run_time": 20.5, "node_id": 2, "task_name": "liquid/Aspirate"},
    ]
    view = _evidence("evidence.stepsFromEvents(data)", events)
    (check,) = view["checks"]
    assert check["decision"] == "hold" and check["overridden"] is True and check["policy"] == "advise"
    assert check["pictures"] == [{"camera": "top", "file": "checks/0001-top.jpg"}] and len(check["findings"]) == 4
    assert len(view["steps"]) == 1
    wanted = _evidence("evidence.VIEW_EVENT_TYPES")
    assert "workflow:check" in wanted and "workflow:check_override" in wanted
    page = (ROOT / "frontend" / "runs.html").read_text(encoding="utf-8")
    assert "for (const check of view.checks) steps.append(renderCheck(check, record.id));" in page
    assert "Held, then run anyway by the operator" in page


# -- checks after steps -----------------------------------------------------------


@needs_node
def test_a_check_after_a_step_is_named_for_the_step_and_shown_with_it():
    assert _evidence("data.map(evidence.describeCheck)", [
        {"check": "step", "task_name": "tips/TipsOn", "policy": "advise", "summary": {"ok": 0, "mismatch": 1}},
        {"check": "step", "task_name": "plate/PickPlace", "policy": "record", "summary": {"ok": 9}},
    ]) == [
        "Camera check after TipsOn (advise): 1 not as expected.",
        "Camera check after PickPlace (record): 9 as expected.",
    ]
    assert _evidence("data.map(evidence.describeFinding)", [
        {"check": "tips_on_head", "verdict": "mismatch", "expected": "present"},
        {"check": "tips_on_head", "verdict": "mismatch", "expected": "absent"},
        {"check": "tips_on_head", "verdict": "unknown", "reason": "most of it is outside the picture"},
        {"check": "tips_on_head", "verdict": "ok", "expected": "present"},
    ]) == [
        "The camera does not see tips on the head.",
        "The camera still sees something under the head where the tips were.",
        "Tips on the head could not be checked (most of it is outside the picture).",
        "Tips on the head: as expected.",
    ]
    events = [
        {"type": "workflow:check", "run_seq": 1, "run_time": 1.0, "check": "deck", "policy": "advise",
         "decision": "pass", "summary": {"ok": 9}, "findings": []},
        {"type": "workflow:node_start", "run_seq": 2, "run_time": 2.0, "node_id": 3, "task_name": "tips/TipsOn"},
        {"type": "workflow:check", "run_seq": 3, "run_time": 9.0, "check": "step", "node_id": 3,
         "task_name": "tips/TipsOn", "policy": "advise", "decision": "hold", "summary": {"mismatch": 1},
         "findings": [{"check": "tips_on_head", "verdict": "mismatch", "expected": "present"}]},
        {"type": "workflow:check_override", "run_seq": 4, "run_time": 20.0, "check": "step", "node_id": 3},
        {"type": "workflow:node_complete", "run_seq": 5, "run_time": 20.1, "node_id": 3, "status": "ok"},
    ]
    view = _evidence("evidence.stepsFromEvents(data)", events)
    assert [check["check"] for check in view["checks"]] == ["deck"] and view["checks"][0]["overridden"] is False
    (step_check,) = view["steps"][0]["checks"]
    assert step_check["decision"] == "hold" and step_check["overridden"] is True
    assert step_check["taskName"] == "tips/TipsOn"


@needs_node
def test_the_steps_offered_a_check_are_the_ones_the_server_checks():
    from pybravo.web import camera_checks

    offered = set(_evidence("Object.keys(evidence.STEP_CHECKS)"))
    assert offered == set(camera_checks.TIP_STEPS) | set(camera_checks.PLATE_STEPS)
    choices = [choice["value"] for choice in _evidence("evidence.STEP_CHECK_CHOICES")]
    assert choices == ["", *camera_checks.POLICIES]


def test_the_designer_sets_step_checks_for_the_workflow_and_for_one_step():
    designer = (ROOT / "frontend" / "designer.html").read_text(encoding="utf-8")
    start = designer.split("function renderStartChecksCard(body, node) {", 1)[1].split("\n}\n", 1)[0]
    assert "node.properties.step_checks = stepSelect.value;" in start
    step = designer.split("function renderStepCheckCard(body, node) {", 1)[1].split("\n}\n", 1)[0]
    # "As the workflow says" removes the step's own setting instead of storing an empty one.
    assert "else delete node.properties.camera_check;" in step
    assert "'camera_check'," in designer.split("const HIDDEN_PROPS = new Set([", 1)[1][:600]
    page = (ROOT / "frontend" / "runs.html").read_text(encoding="utf-8")
    assert "for (const check of step.checks || [])" in page


def test_the_control_panel_reports_what_the_cameras_see_without_changing_anything():
    main = (ROOT / "frontend" / "src" / "main.js").read_text(encoding="utf-8")
    report = main.split("async function logCameraDeckCheck() {", 1)[1].split("\n}\n", 1)[0]
    assert "'/api/vision/checks/deck'" in report and "nothing was checked" in report
    assert "confirm by looking" in report
    # It only reads: the one request it makes is the check itself.
    assert report.count("visionFetch(") == 1 and "apiCall(" not in report and "fetch(`" not in report


# -- comparing with a reference run ---------------------------------------------------


@needs_node
def test_a_comparison_is_summarised_and_indexed_by_picture():
    comparison = {
        "summary": {"same": 10, "different": 1, "unclear": 1, "unknown": 2}, "only_in_run": 2, "only_in_reference": 0,
        "pictures": [{"file": "frames/000002-top.jpg", "verdict": "same"},
                     {"file": "frames/000004-top.jpg", "verdict": "different", "cells": [{"box": [0, 0, 50, 50]}]}],
    }
    assert _evidence("evidence.describeComparison(data)", comparison) == (
        "10 of 14 step pictures look the same as the reference, 1 differ, 1 differ a little, "
        "2 could not be compared. 2 picture(s) of this run have no counterpart.")
    assert _evidence("evidence.describeComparison(data)", {"summary": {}}) == (
        "No pictures of this run have a counterpart in the reference run.")
    by_file = _evidence("evidence.comparisonByFile(data)", comparison)
    assert by_file["frames/000004-top.jpg"]["verdict"] == "different" and len(by_file) == 2
    assert _evidence("evidence.comparisonByFile(null)") == {}
    assert set(_evidence("Object.keys(evidence.COMPARISON_LABELS)")) == {"same", "different", "unclear", "unknown"}


def test_the_runs_page_marks_a_reference_and_compares_against_it():
    page = (ROOT / "frontend" / "runs.html").read_text(encoding="utf-8")
    assert "compareWithReference(record.id)" in page and "/compare`" in page
    assert "setReference(record, !record.reference)" in page
    # Only a run that completed is offered as a reference, as the server also insists.
    assert "if (record.status === 'completed') {" in page
    assert "Pictures can differ for reasons that do not matter" in page
