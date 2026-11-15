"""A run's pictures with what the software believed when each was taken."""

import importlib.util
import json
from pathlib import Path

import pytest

from pybravo.runs.api import build_runs_router
from pybravo.runs.dataset import run_dataset
from pybravo.runs.store import RunStore

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_run_dataset.py"


def picture(seq, node, phase, for_seq, camera="side", task=""):
    return {"type": "workflow:evidence", "kind": "snapshot", "run_seq": seq, "node_id": node, "phase": phase,
            "camera": camera, "task_name": task, "for_seq": for_seq, "file": f"frames/{for_seq:06d}-{camera}.jpg",
            "captured_at": 1000.0 + seq, "offset_ms": 30}


EVENTS = [
    {"type": "workflow:start", "run_seq": 1, "runtime_state": {"tips_on_head": False}},
    {"type": "workflow:check", "run_seq": 2, "check": "deck", "policy": "advise", "decision": "hold",
     "findings": [{"check": "deck_occupancy", "target": "deck/5", "location": 5, "camera": "side",
                   "expected": "empty", "observed": "occupied", "verdict": "mismatch", "confidence": 0.8,
                   "change": 0.7, "reason": "", "region_px": [[1, 2], [3, 4], [5, 6]]}],
     "pictures": [{"camera": "side", "file": "checks/0001-side.jpg"}]},
    {"type": "workflow:check_override", "run_seq": 3, "check": "deck"},
    {"type": "workflow:node_start", "run_seq": 4, "node_id": 3, "task_name": "tips/TipsOn"},
    picture(5, 3, "start", 4, task="tips/TipsOn"),
    {"type": "engine:step_error", "run_seq": 6, "task": "Tips On", "step": "press", "error": "Force not reached"},
    picture(7, None, "incident", 6),
    {"type": "engine:error_action", "run_seq": 8, "action": "retry"},
    {"type": "workflow:tips_change", "run_seq": 9, "tips_on_head": True},
    {"type": "workflow:node_complete", "run_seq": 10, "node_id": 3, "status": "ok"},
    picture(11, 3, "end", 10, task="tips/TipsOn"),
    {"type": "workflow:node_start", "run_seq": 12, "node_id": 4, "task_name": "liquid/Aspirate"},
    picture(13, 4, "start", 12, task="liquid/Aspirate"),
    {"type": "workflow:task_aborted", "run_seq": 14, "node_id": 4, "error": "Aborted by operator"},
    {"type": "workflow:node_complete", "run_seq": 15, "node_id": 4, "status": "ok"},
    picture(16, 4, "end", 15, task="liquid/Aspirate"),
    {"type": "workflow:complete", "run_seq": 17, "status": "aborted"},
]


@pytest.fixture
def recorded(tmp_path):
    store = RunStore(tmp_path / "runs")
    run = store.create(kind="workflow", mode="execute", workflow_id="wf", workflow_name="Serial dilution", profile="384")
    run.append_events(EVENTS)
    for event in EVENTS:
        if event.get("file"):
            run.write_file(event["file"], b"\xff\xd8" + event["file"].encode() + b"\xff\xd9")
    run.write_file("checks/0001-side.jpg", b"\xff\xd8check\xff\xd9")
    run.finish("aborted")
    store.release(run)
    return store, run.id


def test_each_picture_carries_the_step_and_what_was_believed_at_that_moment(recorded):
    store, run_id = recorded
    manifest = run_dataset(store, run_id)
    assert manifest["run"]["workflow_name"] == "Serial dilution" and manifest["run"]["status"] == "aborted"
    assert "believed" in manifest["caveat"] and "people" in manifest["caveat"]
    by_file = {item["file"]: item for item in manifest["pictures"]}
    assert len(by_file) == 6

    before_pickup = by_file["frames/000004-side.jpg"]["labels"]
    assert before_pickup == {"task": "tips/TipsOn", "phase": "start", "tips_on_head_believed": False}
    after_pickup = by_file["frames/000010-side.jpg"]["labels"]
    assert after_pickup["tips_on_head_believed"] is True and after_pickup["phase"] == "end"
    assert by_file["frames/000012-side.jpg"]["labels"]["task"] == "liquid/Aspirate"
    assert by_file["frames/000010-side.jpg"]["captured_at"] == 1011.0


def test_failures_and_the_operators_choices_are_kept_as_labels(recorded):
    store, run_id = recorded
    by_file = {item["file"]: item for item in run_dataset(store, run_id)["pictures"]}
    incident = by_file["frames/000006-side.jpg"]["labels"]
    assert incident["phase"] == "incident" and incident["incident"] == "Force not reached"
    assert incident["operator_action"] == "retry"
    assert by_file["frames/000015-side.jpg"]["labels"]["step_failed"] == "Aborted by operator"

    check = by_file["checks/0001-side.jpg"]
    assert check["kind"] == "check" and check["labels"]["check"] == "deck"
    assert check["labels"]["decision"] == "hold" and check["labels"]["operator_ran_anyway"] is True
    (finding,) = check["labels"]["findings"]
    assert finding["expected"] == "empty" and finding["observed"] == "occupied" and finding["region_px"]


async def test_the_manifest_is_served_and_an_unknown_run_is_a_404(recorded):
    from fastapi import HTTPException

    store, run_id = recorded
    router = build_runs_router(lambda: store)
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/runs/{run_id}/dataset")
    assert len((await endpoint(run_id))["pictures"]) == 6
    with pytest.raises(HTTPException) as missing:
        await endpoint("20260101-000000-abcd")
    assert missing.value.status_code == 404


def _script():
    spec = importlib.util.spec_from_file_location("export_run_dataset", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_export_script_copies_the_pictures_and_writes_one_label_line_each(recorded, tmp_path, capsys):
    store, run_id = recorded
    out = tmp_path / "export"
    assert _script().main(["--runs-dir", str(store.root), "--out", str(out), "--all"]) == 0
    lines = [json.loads(line) for line in (out / "labels.jsonl").read_text().splitlines()]
    assert len(lines) == 6 and all(line["run"]["id"] == run_id for line in lines)
    for line in lines:
        assert (out / line["path"]).read_bytes().startswith(b"\xff\xd8")
    assert "believed" in (out / "README.txt").read_text()
    assert "Exported 6 picture(s) from 1 run(s)" in capsys.readouterr().out


def test_the_export_script_says_when_there_is_nothing_to_do_or_no_such_run(recorded, tmp_path, capsys):
    store, run_id = recorded
    script = _script()
    assert script.main(["--runs-dir", str(store.root), "--out", str(tmp_path / "a")]) == 2
    assert script.main(["--runs-dir", str(store.root), "--out", str(tmp_path / "b"), "20260101-000000-abcd"]) == 2
    errors = capsys.readouterr().err
    assert "No runs to export" in errors and "No run 20260101-000000-abcd" in errors
    # A picture listed in the log but gone from disk is counted, not fatal.
    (store.root / run_id / "frames" / "000004-side.jpg").unlink()
    assert script.main(["--runs-dir", str(store.root), "--out", str(tmp_path / "c"), run_id]) == 0
    assert "1 listed picture(s) were not on disk" in capsys.readouterr().out
