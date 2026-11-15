"""What a run does about what the cameras see.

The rules protected here: a check can hold a run or let it stop, never more;
"advise" holds only on a clear mismatch; "require" holds on anything short of
seen-and-matched and cannot be waved through; and a run with no checks
configured behaves exactly as it did before checks existed.
"""

import asyncio

import pytest

from pybravo.bravo import Bravo
from pybravo.web import camera_checks
from pybravo.web.camera_checks import CameraCheckRunner, decide, deck_check_request, deck_policy
from pybravo.workflow.executor import OperatorCancelled, WorkflowExecutor


def finding(location, verdict, observed=None, expected="empty", reason=""):
    return {"check": "deck_occupancy", "target": f"deck/{location}", "location": location, "expected": expected,
            "expected_label": "Plate" if expected == "occupied" else "", "verdict": verdict,
            "observed": observed or ("empty" if verdict == "ok" else "unknown"), "reason": reason}


OK = [finding(n, "ok") for n in range(1, 10)]
MISMATCH = OK[:4] + [finding(5, "mismatch", "occupied")] + OK[5:]
UNKNOWN = OK[:8] + [finding(9, "unknown", reason="hidden behind position 6")]


def graph(policy=None):
    properties = {} if policy is None else {"deck_check": policy}
    return {"nodes": [{"id": 1, "type": "flow/Start", "properties": properties, "outputs": [{"links": [1]}]},
                      {"id": 2, "type": "flow/End", "properties": {}}],
            "links": [[1, 1, 0, 2, 0, -1]]}


class Vision:
    """Answers deck checks with scripted findings, one set per attempt."""

    def __init__(self, *answers, down=False):
        self.answers = list(answers)
        self.down = down
        self.requests = []

    def request_json(self, path, method="GET", payload=None, timeout=5.0):
        self.requests.append((path, payload))
        if self.down:
            raise ConnectionError("vision service unavailable")
        findings = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return {"findings": findings, "cameras": [{"camera": "top", "usable": True, "captured_at": 100.0}]}

    def request_raw(self, path, timeout=5.0):
        self.requests.append((path, None))
        return b"\xff\xd8picture\xff\xd9", "image/jpeg", {}


class Run:
    """Stands in for the executor: records events and answers holds with a script."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.events = []
        self.holds = []

    def _current_positions(self):
        return {"X": 10.0, "Y": 20.0, "Z": 0.0}

    async def _emit(self, event):
        self.events.append(event)

    async def request_hold(self, payload):
        self.holds.append(payload)
        if not self.answers:
            raise AssertionError("an unexpected hold")
        return self.answers.pop(0)


def runner(policy, vision, saved=None):
    return CameraCheckRunner(graph_data=graph(policy), bravo=Bravo(mode="simulation"), client=lambda: vision,
                             save_picture=(lambda name, data: saved.append(name) or name) if saved is not None else None)


def test_the_policy_comes_from_the_start_node_and_defaults_to_advice():
    assert deck_policy(graph()) == "advise" == camera_checks.DEFAULT_POLICY
    for policy in ("off", "record", "advise", "require"):
        assert deck_policy(graph(policy)) == policy
    assert deck_policy(graph("REQUIRE ")) == "require"
    for nonsense in ("block", "", 3, None):
        assert deck_policy(graph(nonsense)) == "advise"
    assert deck_policy({}) == "advise" and deck_policy({"nodes": [{"type": "flow/End"}]}) == "advise"


@pytest.mark.parametrize("policy, findings, expected", [
    ("off", MISMATCH, "pass"), ("record", MISMATCH, "pass"), ("record", UNKNOWN, "pass"),
    ("advise", OK, "pass"), ("advise", UNKNOWN, "pass"), ("advise", MISMATCH, "hold"),
    ("require", OK, "pass"), ("require", UNKNOWN, "hold"), ("require", MISMATCH, "hold"),
    ("require", [], "hold"),                    # nothing checked is not a pass
    ("advise", [], "pass"),
])
def test_what_each_policy_makes_of_a_set_of_findings(policy, findings, expected):
    assert decide(policy, findings) == expected


def test_each_position_is_asked_about_with_the_space_labware_would_fill():
    bravo = Bravo(mode="simulation")
    placed = None
    for definition in bravo._labware_catalog.list_definitions():
        try:
            bravo.set_labware(5, definition.id)
        except Exception:
            continue
        placed = bravo._deck.get_stack(5).top
        if placed is not None and placed.height > 0:
            break
    request = deck_check_request(bravo, {"X": 0.0, "Y": 0.0, "Z": 0.0})
    by_location = {entry["location"]: entry for entry in request["locations"]}
    assert sorted(by_location) == list(range(1, 10))
    assert by_location[5]["expected_occupied"] is True and by_location[5]["label"] == placed.name
    assert by_location[1]["expected_occupied"] is False and by_location[1]["label"] == ""
    empty = by_location[1]["region"]
    assert empty["upper_mm"][2] - empty["lower_mm"][2] == pytest.approx(15.0)
    occupied = by_location[5]["region"]
    assert occupied["upper_mm"][2] - occupied["lower_mm"][2] == pytest.approx(placed.height)
    # The head is named so a position under it is not mistaken for occupied.
    assert len(request["exclude_boxes"]) == (1 if bravo.profile.head.teach_tip_length_mm else 0)


async def test_off_asks_nothing_and_record_never_holds():
    vision = Vision(MISMATCH)
    run = Run()
    await runner("off", vision).before_run(run)
    assert vision.requests == [] and run.events == []

    await runner("record", vision).before_run(run)
    (event,) = run.events
    assert event["type"] == "workflow:check" and event["decision"] == "pass" and event["policy"] == "record"
    assert event["summary"] == {"ok": 8, "mismatch": 1, "unknown": 0} and run.holds == []


async def test_advice_holds_only_on_a_clear_mismatch():
    run = Run()
    await runner("advise", Vision(UNKNOWN)).before_run(run)
    assert run.holds == [] and run.events[0]["summary"]["unknown"] == 1

    run = Run("continue")
    await runner("advise", Vision(MISMATCH)).before_run(run, node_id=1)
    (hold,) = run.holds
    assert hold["choices"] == ["continue", "retry", "abort"] and hold["node_id"] == 1
    assert "Position 5: something is there" in hold["message"] and "The camera can be wrong" in hold["message"]
    assert [event["type"] for event in run.events] == ["workflow:check", "workflow:check_override"]


async def test_checking_again_looks_again_and_stopping_stops_the_run_before_it_starts():
    vision = Vision(MISMATCH, OK)
    run = Run("retry")
    await runner("advise", vision).before_run(run)
    checks = [event for event in run.events if event["type"] == "workflow:check"]
    assert [event["decision"] for event in checks] == ["hold", "pass"] and [e["attempt"] for e in checks] == [1, 2]
    assert not [event for event in run.events if event["type"] == "workflow:check_override"]

    for answer in ("abort", "", "something else"):
        with pytest.raises(OperatorCancelled, match="did not start"):
            await runner("advise", Vision(MISMATCH)).before_run(Run(answer))


async def test_require_holds_on_anything_unseen_and_cannot_be_waved_through():
    run = Run("continue")
    with pytest.raises(OperatorCancelled):
        await runner("require", Vision(UNKNOWN)).before_run(run)
    (hold,) = run.holds
    assert hold["choices"] == ["retry", "abort"]                     # going on anyway is not offered
    assert "could not be checked (hidden behind position 6)" in hold["message"]
    assert "requires the deck check to pass" in hold["message"]
    assert not [event for event in run.events if event["type"] == "workflow:check_override"]

    run = Run("retry")
    await runner("require", Vision(UNKNOWN, OK)).before_run(run)       # put right, checked again, goes on
    assert len(run.holds) == 1


async def test_cameras_that_cannot_be_reached_hold_a_required_check_and_do_not_hold_an_advised_one():
    run = Run("abort")
    with pytest.raises(OperatorCancelled):
        await runner("require", Vision(OK, down=True)).before_run(run)
    assert all(f["verdict"] == "unknown" and "could not be reached" in f["reason"]
               for f in run.events[0]["findings"]) and len(run.events[0]["findings"]) == 9

    run = Run()
    await runner("advise", Vision(OK, down=True)).before_run(run)
    assert run.holds == [] and run.events[0]["summary"] == {"ok": 0, "mismatch": 0, "unknown": 9}


async def test_the_picture_each_camera_judged_from_is_kept_with_the_check():
    saved = []
    run = Run()
    await runner("record", Vision(OK), saved).before_run(run)
    assert saved == ["checks/0001-top.jpg"]
    assert run.events[0]["pictures"] == [{"camera": "top", "file": "checks/0001-top.jpg"}]


# -- inside a real executor ----------------------------------------------------


class Scripted:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    async def before_run(self, executor, node_id=None):
        self.calls.append(node_id)
        await self.behaviour(executor)


async def _execute(run_checks=None, **options):
    events = []
    bravo = Bravo(mode="simulation")
    bravo.connect()
    options.setdefault("preview_animation", False)
    executor = WorkflowExecutor(bravo, graph(), on_event=events.append,
                                **({"run_checks": run_checks} if run_checks is not None else {}), **options)
    return executor, events


async def test_the_check_runs_before_the_first_step_and_a_refusal_ends_the_run_there():
    async def refuse(executor):
        raise OperatorCancelled("The deck check was not accepted, so the run did not start.")

    checks = Scripted(refuse)
    executor, events = await _execute(checks)
    await executor.execute()
    kinds = [event["type"] for event in events]
    assert checks.calls == [1]
    assert "workflow:node_start" not in kinds and kinds[-1] == "workflow:error"
    assert "did not start" in events[-1]["error"]


async def test_a_hold_waits_for_the_operator_and_the_run_can_be_stopped_while_held():
    answered = []

    async def hold(executor):
        answered.append(await executor.request_hold({"check": "deck", "choices": ["continue", "retry", "abort"]}))

    executor, events = await _execute(Scripted(hold))
    running = asyncio.ensure_future(executor.execute())
    while not any(event["type"] == "workflow:check_hold" for event in events):
        await asyncio.sleep(0.01)
    held = next(event for event in events if event["type"] == "workflow:check_hold")
    assert "workflow:node_start" not in [event["type"] for event in events]       # nothing has moved on
    assert executor.resolve_user_prompt(held["request_id"], "continue") is True
    await running
    assert answered == ["continue"] and events[-1]["type"] == "workflow:complete"

    executor, events = await _execute(Scripted(hold))
    running = asyncio.ensure_future(executor.execute())
    while not any(event["type"] == "workflow:check_hold" for event in events):
        await asyncio.sleep(0.01)
    executor.abort()
    await running
    assert "workflow:node_start" not in [event["type"] for event in events]


async def test_runs_with_no_checks_and_simulated_runs_are_exactly_as_before():
    plain_executor, plain = await _execute()
    await plain_executor.execute()

    async def must_not_run(executor):
        raise AssertionError("checks must not run here")

    quiet = Scripted(lambda executor: asyncio.sleep(0))
    checked_executor, checked = await _execute(quiet)
    await checked_executor.execute()
    assert [event["type"] for event in checked] == [event["type"] for event in plain]
    assert quiet.calls == [1]

    preview_executor, preview = await _execute(Scripted(must_not_run), preview_animation=True)
    await preview_executor.execute()                                 # a preview is not a real run
    assert preview[-1]["type"] == "workflow:complete"


async def test_a_hold_stays_answerable_for_a_page_that_arrives_late():
    """The page that first showed the question may be closed or reloaded while the run waits."""
    from pybravo.web import server

    async def hold(executor):
        await executor.request_hold({"check": "deck", "policy": "require", "choices": ["retry", "abort"],
                                     "message": "The deck could not be fully checked."})

    executor, events = await _execute(Scripted(hold))
    assert executor.pending_hold is None
    running = asyncio.ensure_future(executor.execute())
    while executor.pending_hold is None:
        await asyncio.sleep(0.01)

    previous = server._active_workflow_executor
    server._active_workflow_executor = executor
    executor.run_id = "20261114-190000-ab12"
    try:
        pending = (await server.pending_workflow_hold())["hold"]
        assert pending["type"] == "workflow:check_hold" and pending["choices"] == ["retry", "abort"]
        assert pending["run_id"] == "20261114-190000-ab12" and pending["request_id"]
        assert executor.resolve_user_prompt(pending["request_id"], "retry") is True
        await running
        assert executor.pending_hold is None
        assert (await server.pending_workflow_hold()) == {"hold": None}
        server._active_workflow_executor = None
        assert (await server.pending_workflow_hold()) == {"hold": None}
    finally:
        server._active_workflow_executor = previous
