"""Comparing a run with a reference run of the same workflow."""

import pytest
from fastapi import HTTPException

from pybravo.runs.api import build_runs_router
from pybravo.runs.compare import compare_runs, pair_runs, snapshots
from pybravo.runs.store import RunStore
from pybravo.vision import hub_api
from tests.fakes import render
from tests.test_vision_checks import ABOVE, scene


def picture(seq, node, phase, camera="top", task="liquid/Aspirate"):
    return {"type": "workflow:evidence", "kind": "snapshot", "run_seq": seq, "node_id": node, "phase": phase,
            "camera": camera, "task_name": task, "file": f"frames/{seq:06d}-{camera}.jpg", "for_seq": seq - 1}


def test_pictures_are_matched_by_step_phase_time_round_and_camera():
    events = [picture(2, 3, "start"), picture(4, 3, "end"), picture(6, 3, "start"), picture(8, 3, "end"),
              picture(9, 4, "start", camera="side"),
              {"type": "workflow:evidence", "kind": "snapshot", "run_seq": 10, "node_id": None, "phase": "incident",
               "camera": "top", "file": "frames/000010-top.jpg"},
              {"type": "workflow:evidence", "kind": "clip", "run_seq": 11, "camera": "top", "file": "clips/x/index.json"},
              {"type": "workflow:node_start", "run_seq": 12, "node_id": 3}]
    keys = snapshots(events)
    assert set(keys) == {(3, "start", 0, "top"), (3, "end", 0, "top"), (3, "start", 1, "top"), (3, "end", 1, "top"),
                         (4, "start", 0, "side")}
    assert keys[(3, "start", 1, "top")]["file"] == "frames/000006-top.jpg"       # the second time round the loop


def test_only_pictures_both_runs_have_are_paired_and_the_rest_are_counted():
    run = [picture(2, 3, "start"), picture(4, 3, "end"), picture(6, 5, "start")]
    reference = [picture(12, 3, "start"), picture(14, 3, "end"), picture(16, 4, "start"), picture(18, 4, "end")]
    paired = pair_runs(run, reference)
    assert [(pair["node_id"], pair["phase"], pair["file"], pair["reference_file"]) for pair in paired["pairs"]] == [
        (3, "start", "frames/000002-top.jpg", "frames/000012-top.jpg"),
        (3, "end", "frames/000004-top.jpg", "frames/000014-top.jpg")]
    assert paired["only_in_run"] == 1 and paired["only_in_reference"] == 2


def _run_with_pictures(store, pictures, status="completed", **meta):
    """A finished run whose step pictures are the given images, in order: node 3 start, node 3 end, ..."""
    run = store.create(kind="workflow", **{"mode": "execute", "workflow_id": "wf", **meta})
    events = []
    for index, image in enumerate(pictures):
        event = picture(2 * index + 2, 3 + index // 2, "start" if index % 2 == 0 else "end")
        if image is not None:
            run.write_file(event["file"], render.jpeg(image))
        events.append(event)
    run.append_events(events)
    run.finish(status)
    store.release(run)
    return run.id


async def _vision_compare(pairs):
    return (await hub_api.compare_pictures({"pairs": pairs}))["results"]


async def _read(path):
    return path.read_bytes()


async def test_a_run_like_its_reference_is_the_same_and_a_step_that_differs_is_found(tmp_path):
    store = RunStore(tmp_path)
    plate_at_2 = render.render(ABOVE, scene((2,)))
    plate_at_2_and_7 = render.render(ABOVE, scene((2, 7)))
    reference = _run_with_pictures(store, [plate_at_2, plate_at_2_and_7])
    # Same workflow again: step 3 started the same, but its move left nothing at position 7.
    again = _run_with_pictures(store, [render.render(ABOVE, scene((2,)), noise=3.0, brightness=0.9),
                                       render.render(ABOVE, scene((2,)), noise=3.0)])
    wanted = {"workflow:evidence"}
    result = await compare_runs(store.run_dir(again), store.run_dir(reference), store.events(again, types=wanted),
                                store.events(reference, types=wanted), _vision_compare, _read)
    start, end = result["pictures"]
    assert (start["phase"], start["verdict"]) == ("start", "same")
    assert (end["phase"], end["verdict"]) == ("end", "different") and end["cells"] and end["width"] == 800
    assert result["summary"] == {"same": 1, "different": 1, "unclear": 0, "unknown": 0}
    assert result["only_in_run"] == 0 and result["truncated"] is False


async def test_a_missing_picture_is_unknown_and_does_not_stop_the_rest(tmp_path):
    store = RunStore(tmp_path)
    image = render.render(ABOVE, scene())
    reference = _run_with_pictures(store, [image, image])
    again = _run_with_pictures(store, [image, None])                      # the second picture was never stored
    wanted = {"workflow:evidence"}
    result = await compare_runs(store.run_dir(again), store.run_dir(reference), store.events(again, types=wanted),
                                store.events(reference, types=wanted), _vision_compare, _read)
    assert [item["verdict"] for item in result["pictures"]] == ["same", "unknown"]
    assert result["pictures"][1]["reason"] == "a picture is missing"


def test_a_workflow_has_one_reference_per_mode_and_only_a_completed_run_can_be_it(tmp_path):
    store = RunStore(tmp_path)
    first = _run_with_pictures(store, [])
    second = _run_with_pictures(store, [])
    simulated = _run_with_pictures(store, [], mode="simulate")
    other_workflow = _run_with_pictures(store, [], workflow_id="other")
    failed = _run_with_pictures(store, [], status="error")
    going = store.create(kind="workflow", mode="execute", workflow_id="wf")

    assert store.reference_for("wf", "execute") is None
    assert store.set_reference(first, True)["reference"] is True
    store.set_reference(simulated, True)
    store.set_reference(other_workflow, True)
    assert store.reference_for("wf", "execute") == first and store.reference_for("wf", "simulate") == simulated
    store.set_reference(second, True)                                    # replaces the first, and only the first
    assert store.reference_for("wf", "execute") == second
    assert store.get(first)["reference"] is False and store.get(simulated)["reference"] is True
    assert store.reference_for("other", "execute") == other_workflow
    store.set_reference(second, False)
    assert store.reference_for("wf", "execute") is None

    with pytest.raises(ValueError, match="completed"):
        store.set_reference(failed, True)
    with pytest.raises(RuntimeError):
        store.set_reference(going.id, True)
    with pytest.raises(KeyError):
        store.set_reference("20260101-000000-abcd", True)
    assert store.reference_for(None, "execute") is None


@pytest.fixture
def routes(tmp_path):
    store = RunStore(tmp_path)
    router = build_runs_router(lambda: store, compare=_vision_compare)
    return store, {(route.path, next(iter(route.methods))): route.endpoint for route in router.routes}


async def test_runs_are_compared_with_the_marked_reference_through_the_api(routes):
    store, endpoints = routes
    reference = _run_with_pictures(store, [render.render(ABOVE, scene((2,))), render.render(ABOVE, scene((2, 7)))])
    again = _run_with_pictures(store, [render.render(ABOVE, scene((2,))), render.render(ABOVE, scene((2,)))])
    compare = endpoints[("/api/runs/{run_id}/compare", "GET")]

    with pytest.raises(HTTPException) as none_yet:
        await compare(again)
    assert none_yet.value.status_code == 404 and "no reference run yet" in none_yet.value.detail

    marked = await endpoints[("/api/runs/{run_id}/reference", "PUT")](reference, {"reference": True})
    assert marked["reference"] is True
    result = await compare(again)
    assert result["reference_id"] == reference and result["summary"]["different"] == 1 and result["notes"] == []
    assert (await compare(again, reference=reference))["summary"] == result["summary"]

    with pytest.raises(HTTPException) as itself:
        await compare(reference)
    assert itself.value.status_code == 400
    with pytest.raises(HTTPException) as unknown:
        await compare("20260101-000000-abcd")
    assert unknown.value.status_code == 404
    with pytest.raises(HTTPException) as not_done:
        failed = _run_with_pictures(store, [], status="aborted")
        await endpoints[("/api/runs/{run_id}/reference", "PUT")](failed, {"reference": True})
    assert not_done.value.status_code == 409


async def test_comparing_says_when_the_two_runs_are_not_like_for_like_and_needs_the_vision_service(routes, tmp_path):
    store, endpoints = routes
    image = render.render(ABOVE, scene())
    simulated = _run_with_pictures(store, [image, image], mode="simulate", workflow_id="other")
    real = _run_with_pictures(store, [image, image])
    result = await endpoints[("/api/runs/{run_id}/compare", "GET")](real, reference=simulated)
    assert result["notes"] == ["These are runs of different workflows.",
                               "One of these runs was simulated and the other was not."]

    bare = build_runs_router(lambda: store)
    compare = next(route.endpoint for route in bare.routes if route.path == "/api/runs/{run_id}/compare")
    with pytest.raises(HTTPException) as unavailable:
        await compare(real, reference=simulated)
    assert unavailable.value.status_code == 503
