"""Run folders: where a run's events and pictures are kept."""

import json
import os
import time

import pytest

from pybravo.runs.store import RUN_ID, RunStore, retention_limits, runs_root, safe_relative_path


def test_runs_live_outside_the_repository_unless_told_otherwise(monkeypatch, tmp_path):
    monkeypatch.delenv("PYBRAVO_RUNS_DIR", raising=False)
    assert runs_root().parts[-2:] == (".pybravo", "runs")
    monkeypatch.setenv("PYBRAVO_RUNS_DIR", str(tmp_path / "elsewhere"))
    assert runs_root() == tmp_path / "elsewhere"


def test_a_run_gets_an_id_a_folder_and_a_record(tmp_path):
    store = RunStore(tmp_path)
    run = store.create(kind="workflow", mode="simulate", workflow_id="wf1", workflow_name="Serial dilution")
    assert RUN_ID.fullmatch(run.id) and (tmp_path / run.id / "run.json").is_file()
    record = store.get(run.id)
    assert record["status"] == "running" and record["workflow_name"] == "Serial dilution"
    assert record["ended_at"] is None and record["started_at"] <= time.time()

    run.append_events([{"type": "workflow:start", "run_seq": 1}, {"type": "workflow:complete", "run_seq": 2}])
    run.finish("completed")
    store.release(run)
    record = store.get(run.id)
    assert record["status"] == "completed" and record["events"] == 2 and record["ended_at"] >= record["started_at"]


def test_runs_are_listed_newest_first_and_ids_do_not_collide(tmp_path):
    store = RunStore(tmp_path)
    runs = [store.create(kind="workflow", number=number) for number in range(5)]
    assert len({run.id for run in runs}) == 5
    # All five start within one second, so their ids alone cannot order them.
    assert [record["id"] for record in store.list()] == [run.id for run in reversed(runs)]
    assert [record["id"] for record in store.list(limit=2)] == [runs[4].id, runs[3].id]
    assert RunStore(tmp_path / "nothing-here").list() == []


def test_a_run_whose_server_stopped_first_reads_as_interrupted(tmp_path):
    run = RunStore(tmp_path).create(kind="workflow")
    # A new server process: it has no memory of the run being active.
    assert RunStore(tmp_path).get(run.id)["status"] == "interrupted"


def test_events_come_back_in_order_filtered_and_survive_a_torn_last_line(tmp_path):
    store = RunStore(tmp_path)
    run = store.create(kind="workflow")
    run.append_events([{"type": "workflow:node_start", "run_seq": 1, "node_id": 4},
                       {"type": "workflow:positions", "run_seq": 2},
                       {"type": "workflow:node_complete", "run_seq": 3, "node_id": 4}])
    with open(run.path / "events.jsonl", "a", encoding="utf-8") as log:
        log.write('{"type": "workflow:node_st')  # the server died mid-write
    assert [event["run_seq"] for event in store.events(run.id)] == [1, 2, 3]
    assert [event["run_seq"] for event in store.events(run.id, after=1)] == [2, 3]
    assert [event["run_seq"] for event in store.events(run.id, types={"workflow:node_start"})] == [1]
    assert len(store.events(run.id, limit=2)) == 2


def test_an_event_that_cannot_be_written_as_json_still_leaves_a_line(tmp_path):
    store = RunStore(tmp_path)
    run = store.create(kind="workflow")

    class Axis:
        name = "Z"

    loop = {}
    loop["self"] = loop
    run.append_events([{"type": "workflow:positions", "run_seq": 1, "axis": Axis(), "when": object()},
                       {"type": "workflow:vars_update", "run_seq": 2, "vars": loop}])
    first, second = store.events(run.id)
    assert first["axis"] == "Z" and isinstance(first["when"], str)
    assert second == {"type": "workflow:vars_update", "run_id": None, "run_seq": 2, "run_time": None,
                      "node_id": None, "unreadable": True}


def test_files_are_stored_under_the_run_and_nothing_can_reach_outside_it(tmp_path):
    store = RunStore(tmp_path / "runs")
    run = store.create(kind="workflow")
    (tmp_path / "secret.txt").write_text("not a run file")
    assert run.write_file("frames/000012-side.jpg", b"\xff\xd8picture\xff\xd9") == "frames/000012-side.jpg"
    assert store.file(run.id, "frames/000012-side.jpg").read_bytes() == b"\xff\xd8picture\xff\xd9"
    assert not list(run.path.rglob("*.part"))

    for unsafe in ("../secret.txt", "frames/../../secret.txt", "/etc/passwd", "frames//x.jpg", "",
                   ".hidden", "frames/..", "a/b/c/d/e.jpg", "frames\\..\\x", "frames/%2e%2e/x"):
        with pytest.raises(ValueError):
            safe_relative_path(unsafe)
        with pytest.raises(ValueError):
            store.file(run.id, unsafe)
        with pytest.raises(ValueError):
            run.write_file(unsafe, b"x")
    with pytest.raises(KeyError):
        store.file(run.id, "frames/missing.jpg")
    for bad_id in ("..", "20260101-000000-zzzz", "../" + run.id, run.id + "/..", "nope"):
        with pytest.raises(KeyError):
            store.get(bad_id)
        with pytest.raises(KeyError):
            store.file(bad_id, "run.json")


def test_delete_removes_a_finished_run_and_refuses_one_still_going(tmp_path):
    store = RunStore(tmp_path)
    run = store.create(kind="workflow")
    with pytest.raises(RuntimeError):
        store.delete(run.id)
    run.finish("completed")
    store.release(run)
    store.delete(run.id)
    assert not run.path.exists()
    with pytest.raises(KeyError):
        store.delete(run.id)


def _finished_run(store, size, age_s=0.0):
    run = store.create(kind="workflow")
    run.write_file("frames/000001-side.jpg", b"x" * size)
    run.finish("completed")
    store.release(run)
    if age_s:
        old = time.time() - age_s
        os.utime(run.path, (old, old))
    return run.id


def test_prune_removes_the_oldest_runs_past_the_size_or_age_allowed(tmp_path):
    store = RunStore(tmp_path)
    old = _finished_run(store, 1000, age_s=40 * 86400)
    middle = _finished_run(store, 600_000)
    newest = _finished_run(store, 600_000)
    going = store.create(kind="workflow")

    assert store.prune(max_bytes=0, max_age_s=0) == []                      # no limits: nothing goes
    assert store.prune(max_bytes=10 ** 9, max_age_s=30 * 86400) == [old]    # too old
    ids = {record["id"] for record in store.list()}
    assert ids == {middle, newest, going.id}
    assert store.prune(max_bytes=700_000, max_age_s=0) == [middle]          # over the size: oldest goes first
    assert {record["id"] for record in store.list()} == {newest, going.id}
    assert store.prune(max_bytes=1, max_age_s=0) == [newest]                # a run still going is never removed
    assert [record["id"] for record in store.list()] == [going.id]


def test_retention_limits_come_from_the_environment(monkeypatch):
    monkeypatch.delenv("PYBRAVO_RUNS_MAX_GB", raising=False)
    monkeypatch.delenv("PYBRAVO_RUNS_MAX_DAYS", raising=False)
    assert retention_limits() == (20 * 1024 ** 3, 30 * 86400.0)
    monkeypatch.setenv("PYBRAVO_RUNS_MAX_GB", "0.5")
    monkeypatch.setenv("PYBRAVO_RUNS_MAX_DAYS", "0")
    assert retention_limits() == (512 * 1024 ** 2, 0.0)
    monkeypatch.setenv("PYBRAVO_RUNS_MAX_GB", "lots")
    assert retention_limits()[0] == 20 * 1024 ** 3


def test_run_record_is_plain_json_on_disk(tmp_path):
    run = RunStore(tmp_path).create(kind="workflow", mode="execute", profile="384")
    assert json.loads((run.path / "run.json").read_text())["profile"] == "384"
