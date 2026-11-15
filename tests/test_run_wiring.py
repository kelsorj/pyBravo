"""Workflow runs started through the server are recorded, and recording changes nothing else."""

from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from pybravo.bravo import Bravo
from pybravo.runs.store import RunStore, runs_root
from pybravo.web import server
from pybravo.workflow.protocols import api as protocol_api

WORKFLOW = {
    "name": "One wait",
    "deck": {},
    "graph": {
        "nodes": [
            {"id": 1, "type": "flow/Start", "properties": {}, "outputs": [{"links": [1]}]},
            {"id": 2, "type": "system/Wait", "properties": {"duration_s": 1}, "outputs": [{"links": [2]}]},
            {"id": 3, "type": "flow/End", "properties": {}},
        ],
        "links": [[1, 1, 0, 2, 0, -1], [2, 2, 0, 3, 0, -1]],
    },
}


@pytest.fixture
def idle_server(monkeypatch):
    bravo = Bravo(mode="simulation")
    scheduled = []
    monkeypatch.setattr(server, "_active_workflow_executor", None)
    monkeypatch.setattr(server, "_workflow_start_lock", asyncio.Lock())
    monkeypatch.setattr(server, "_bravo", bravo)
    monkeypatch.setattr(server, "_profile_path", None)
    monkeypatch.setattr(server, "_get_workflow_storage", lambda: SimpleNamespace(
        get_workflow=lambda identity: copy.deepcopy(WORKFLOW) if identity == "one-wait" else None))
    real_ensure_future = asyncio.ensure_future

    def schedule(coro):
        task = real_ensure_future(coro)
        scheduled.append(task)
        return task

    monkeypatch.setattr(server.asyncio, "ensure_future", schedule)
    sent = []

    async def broadcast(event):
        sent.append(event)

    monkeypatch.setattr(server.ws_manager, "broadcast", broadcast)
    return SimpleNamespace(bravo=bravo, scheduled=scheduled, sent=sent)


async def _run_to_the_end(idle_server, started):
    await asyncio.gather(*idle_server.scheduled)
    store = server._get_run_store()
    deadline = time.monotonic() + 10
    while store.is_active(started["run_id"]) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return store


def test_tests_never_record_runs_in_the_home_folder(tmp_path_factory):
    assert str(runs_root()).startswith(str(tmp_path_factory.getbasetemp()))


async def test_a_simulated_run_is_recorded_from_start_to_finish(idle_server):
    started = await server.simulate_designer_workflow("one-wait")
    assert started["status"] == "started" and started["run_id"]
    store = await _run_to_the_end(idle_server, started)

    record = store.get(started["run_id"])
    assert record["status"] == "completed" and record["mode"] == "simulate"
    assert record["workflow_id"] == "one-wait" and record["workflow_name"] == "One wait"
    assert record["controller_type"] == "simulation" and record["reviewed"] is False

    events = store.events(started["run_id"])
    kinds = [event["type"] for event in events]
    assert kinds[0] == "workflow:start" and kinds[-1] == "workflow:complete"
    assert kinds.count("workflow:node_start") == 2 and kinds.count("workflow:node_complete") == 2
    assert [event["run_seq"] for event in events] == list(range(1, len(events) + 1))
    assert all(event["run_id"] == started["run_id"] for event in events)

    # Pages get the stamped copy, so they know which run and where in it each event belongs.
    workflow_events = [event for event in idle_server.sent if str(event.get("type", "")).startswith("workflow:")]
    assert workflow_events and all(event.get("run_id") == started["run_id"] for event in workflow_events)
    # The engine is no longer being watched.
    assert not server._active_workflow_executor


async def test_recording_leaves_the_protocol_record_exactly_as_it_was(idle_server, monkeypatch):
    seen = []
    release = {"session_id": "s1", "revision": 1, "workflow_id": "one-wait", "events": []}
    monkeypatch.setattr(protocol_api, "execution_release", lambda *args, **kwargs: release, raising=False)
    monkeypatch.setattr(protocol_api, "record_execution", lambda run, event: seen.append(event))

    recorded = []
    real_start = server._start_run_session

    def start(*args, **kwargs):
        session = real_start(*args, **kwargs)
        real_record = session.record

        def record(event):
            # What the protocol record was given, at the moment the run record is given the same event.
            recorded.append((event, copy.deepcopy(event)))
            return real_record(event)

        session.record = record
        return session

    monkeypatch.setattr(server, "_start_run_session", start)
    started = await server.simulate_designer_workflow("one-wait")
    await _run_to_the_end(idle_server, started)
    assert recorded
    for original, before in recorded:
        assert original == before                               # stamping happened on a copy
        assert "run_id" not in original and "run_seq" not in original


async def test_a_run_that_cannot_be_recorded_runs_all_the_same(idle_server, monkeypatch, tmp_path):
    blocked = tmp_path / "in-the-way"
    blocked.write_text("a file where the runs folder should be")
    monkeypatch.setattr(server, "_run_store", RunStore(blocked))
    started = await server.simulate_designer_workflow("one-wait")
    assert started["status"] == "started" and "run_id" not in started
    await asyncio.gather(*idle_server.scheduled)
    kinds = [event.get("type") for event in idle_server.sent]
    assert "workflow:complete" in kinds and all("run_id" not in event for event in idle_server.sent)


async def test_a_refused_launch_leaves_no_run_behind(idle_server):
    before = {record["id"] for record in server._get_run_store().list()}
    with pytest.raises(HTTPException) as refused:
        await server.simulate_designer_workflow("no-such-workflow")
    assert refused.value.status_code == 404
    assert {record["id"] for record in server._get_run_store().list()} == before
    assert not idle_server.bravo._engine._observers


async def test_the_engine_is_watched_only_while_the_run_lasts(idle_server, monkeypatch):
    watched = []
    real_start = server._start_run_session

    def start(workflow_id, data, mode, target_bravo, reviewed):
        session = real_start(workflow_id, data, mode, target_bravo, reviewed)
        watched.append((target_bravo._engine, list(target_bravo._engine._observers)))
        return session

    monkeypatch.setattr(server, "_start_run_session", start)
    started = await server.simulate_designer_workflow("one-wait")
    await _run_to_the_end(idle_server, started)
    engine, during = watched[0]
    assert len(during) == 1 and engine._observers == []


# -- camera checks ---------------------------------------------------------------


@pytest.fixture
def launched(idle_server, monkeypatch):
    """Capture what the executor is built with, without running anything."""
    from pybravo.workflow.executor import WorkflowExecutor

    built = []

    class Captured(WorkflowExecutor):
        def __init__(self, *args, **kwargs):
            built.append(kwargs)

        async def execute(self):
            pass

    monkeypatch.setattr("pybravo.workflow.executor.WorkflowExecutor", Captured)
    monkeypatch.setattr(server, "_validate_workflow_liquid_classes", lambda graph, robot: [])
    monkeypatch.setattr(protocol_api, "check_execution_release", lambda *args: None)
    idle_server.bravo._initialized = True
    idle_server.bravo.connect()
    # A real run is refused on the simulation controller, so the profile says it is an
    # instrument. Nothing is sent anywhere: the executor above never executes.
    idle_server.bravo._profile.connection.controller_type = "darwin_native"
    return built


def _workflow_with_policy(monkeypatch, policy):
    workflow = copy.deepcopy(WORKFLOW)
    if policy is not None:
        workflow["graph"]["nodes"][0]["properties"]["deck_check"] = policy
    monkeypatch.setattr(server, "_get_workflow_storage", lambda: SimpleNamespace(get_workflow=lambda identity: workflow))


async def test_a_real_run_with_vision_on_is_given_camera_checks_and_a_simulated_one_is_not(idle_server, launched,
                                                                                           monkeypatch):
    idle_server.bravo.profile.vision.enabled = True
    await server.execute_designer_workflow("one-wait")
    await asyncio.gather(*idle_server.scheduled)
    assert type(launched[-1]["run_checks"]).__name__ == "CameraCheckRunner"

    idle_server.scheduled.clear()
    await server.simulate_designer_workflow("one-wait")
    await asyncio.gather(*idle_server.scheduled)
    assert "run_checks" not in launched[-1]


async def test_with_vision_off_a_run_goes_ahead_unchecked_unless_the_workflow_requires_the_check(idle_server, launched,
                                                                                                monkeypatch):
    idle_server.bravo.profile.vision.enabled = False
    for policy in (None, "advise", "record", "off"):
        _workflow_with_policy(monkeypatch, policy)
        idle_server.scheduled.clear()
        await server.execute_designer_workflow("one-wait")
        await asyncio.gather(*idle_server.scheduled)
        assert "run_checks" not in launched[-1], policy

    _workflow_with_policy(monkeypatch, "require")
    before = len(launched)
    with pytest.raises(HTTPException) as refused:
        await server.execute_designer_workflow("one-wait")
    assert refused.value.status_code == 409 and "requires a camera deck check" in refused.value.detail
    assert len(launched) == before and server._active_workflow_executor is None
