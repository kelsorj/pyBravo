"""The routes for looking at recorded runs."""

import pytest
from fastapi import HTTPException

from pybravo.runs.api import build_runs_router
from pybravo.runs.store import RunStore
from pybravo.web import server


@pytest.fixture
def api(tmp_path):
    store = RunStore(tmp_path / "runs")
    router = build_runs_router(lambda: store)
    routes = {(route.path, next(iter(route.methods))): route.endpoint for route in router.routes}
    (tmp_path / "secret.txt").write_text("outside every run")
    return store, routes


def _finished_run(store, **meta):
    run = store.create(kind="workflow", mode="simulate", **meta)
    run.append_events([
        {"type": "workflow:start", "run_seq": 1},
        {"type": "workflow:node_start", "run_seq": 2, "node_id": 5},
        {"type": "workflow:evidence", "run_seq": 3, "kind": "snapshot", "file": "frames/000002-side.jpg"},
        {"type": "workflow:complete", "run_seq": 4, "status": "ok"},
    ])
    run.write_file("frames/000002-side.jpg", b"\xff\xd8picture\xff\xd9")
    run.write_file("clips/000002/side/index.json", b'{"frames":[]}')
    run.finish("completed")
    store.release(run)
    return run.id


async def test_runs_are_listed_newest_first_with_how_they_ended(api):
    store, routes = api
    first = _finished_run(store, workflow_name="First")
    second = _finished_run(store, workflow_name="Second")
    listed = await routes[("/api/runs", "GET")]()
    assert {run["id"] for run in listed["runs"]} == {first, second}
    assert [run["id"] for run in listed["runs"]] == sorted([first, second], reverse=True)
    assert all(run["status"] == "completed" and run["events"] == 4 for run in listed["runs"])
    assert len((await routes[("/api/runs", "GET")](limit=1))["runs"]) == 1
    assert (await routes[("/api/runs/{run_id}", "GET")](second))["workflow_name"] == "Second"


async def test_events_can_be_read_in_full_from_a_point_and_by_type(api):
    store, routes = api
    run_id = _finished_run(store)
    events = routes[("/api/runs/{run_id}/events", "GET")]
    assert [event["run_seq"] for event in (await events(run_id))["events"]] == [1, 2, 3, 4]
    assert [event["run_seq"] for event in (await events(run_id, after=2))["events"]] == [3, 4]
    picked = await events(run_id, types="workflow:evidence, workflow:complete")
    assert [event["type"] for event in picked["events"]] == ["workflow:evidence", "workflow:complete"]


async def test_pictures_are_served_with_their_type_and_nothing_outside_a_run_can_be_reached(api):
    store, routes = api
    run_id = _finished_run(store)
    files = routes[("/api/runs/{run_id}/files/{name:path}", "GET")]
    picture = await files(run_id, "frames/000002-side.jpg")
    assert picture.media_type == "image/jpeg" and picture.headers["x-content-type-options"] == "nosniff"
    assert (await files(run_id, "clips/000002/side/index.json")).media_type == "application/json"

    for unsafe in ("../secret.txt", "../../secret.txt", "frames/../../../secret.txt", "/etc/passwd",
                   "frames/%2e%2e/secret.txt", ".part"):
        with pytest.raises(HTTPException) as refused:
            await files(run_id, unsafe)
        assert refused.value.status_code == 400, unsafe
    with pytest.raises(HTTPException) as missing:
        await files(run_id, "frames/000099-side.jpg")
    assert missing.value.status_code == 404
    for bad_run in ("..", "20260101-000000-abcd", "nope"):
        for call in (lambda bad=bad_run: files(bad, "run.json"),
                     lambda bad=bad_run: routes[("/api/runs/{run_id}", "GET")](bad),
                     lambda bad=bad_run: routes[("/api/runs/{run_id}/events", "GET")](bad)):
            with pytest.raises(HTTPException) as unknown:
                await call()
            assert unknown.value.status_code == 404


async def test_delete_removes_a_finished_run_and_refuses_one_still_going(api):
    store, routes = api
    delete = routes[("/api/runs/{run_id}", "DELETE")]
    going = store.create(kind="workflow")
    with pytest.raises(HTTPException) as refused:
        await delete(going.id)
    assert refused.value.status_code == 409 and going.path.is_dir()

    run_id = _finished_run(store)
    assert await delete(run_id) == {"ok": True, "deleted": run_id}
    assert not (store.root / run_id).exists()
    with pytest.raises(HTTPException) as gone:
        await delete(run_id)
    assert gone.value.status_code == 404


def test_run_routes_are_in_the_api_schema_under_runs():
    paths = server.app.openapi()["paths"]
    for path in ("/api/runs", "/api/runs/{run_id}", "/api/runs/{run_id}/events", "/api/runs/{run_id}/files/{name}"):
        assert path in paths, path
    assert paths["/api/runs"]["get"]["tags"] == ["Runs"]
    assert "delete" in paths["/api/runs/{run_id}"]
