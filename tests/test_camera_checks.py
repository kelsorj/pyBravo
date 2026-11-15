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


# -- checks after individual steps ---------------------------------------------------

from pybravo.web.camera_checks import step_policy  # noqa: E402


def tips_finding(verdict, expected="present", reason=""):
    observed = {"ok": expected, "mismatch": "absent" if expected == "present" else "present"}.get(verdict, "unknown")
    return {"check": "tips_on_head", "target": "head/tips", "expected": expected, "observed": observed,
            "verdict": verdict, "reason": reason}


class TipBravo:
    """Just enough of a Bravo for the runner: a head with a teach-tip length, and tips that come and go."""

    def __init__(self):
        from pybravo.bravo import Bravo

        self._real = Bravo(mode="simulation")
        self._real.profile.head.teach_tip_length_mm = 50.0
        self._tips_on_head = False
        self._attached_tip_length_mm = None

    def __getattr__(self, name):
        return getattr(self._real, name)


def step_runner(vision, bravo, start_policy=None, clock=lambda: 500.0):
    data = graph()
    if start_policy is not None:
        data["nodes"][0]["properties"]["step_checks"] = start_policy
    return CameraCheckRunner(graph_data=data, bravo=bravo, client=lambda: vision, clock=clock)


def test_a_steps_own_setting_wins_then_the_workflows_then_the_default():
    data = graph()
    assert step_policy(data, {}) == "advise" and step_policy(data, None) == "advise"
    data["nodes"][0]["properties"]["step_checks"] = "record"
    assert step_policy(data, {}) == "record"
    assert step_policy(data, {"camera_check": "require"}) == "require"
    assert step_policy(data, {"camera_check": "nonsense"}) == "record"
    # The deck check before the run has its own setting and is not changed by this one.
    assert deck_policy(data) == "advise"


async def test_steps_with_nothing_to_look_at_are_left_alone_and_off_means_off():
    vision = Vision(OK)
    run = Run()
    checks = step_runner(vision, TipBravo())
    for node_type in ("system/Home", "sensor/ReadBarcode", "system/DockGripper"):
        await checks.before_node(run, 3, node_type, {})
        await checks.after_node(run, 3, node_type, {})
    await checks.before_node(run, 4, "tips/TipsOn", {"camera_check": "off"})
    await checks.after_node(run, 4, "tips/TipsOn", {"camera_check": "off"})
    assert vision.requests == [] and run.events == [] and run.holds == []


async def test_after_a_pickup_the_space_under_the_head_is_compared_with_before_the_step():
    bravo = TipBravo()
    vision = Vision([tips_finding("ok")])
    run = Run()
    checks = step_runner(vision, bravo)
    await checks.before_node(run, 3, "tips/TipsOn", {})
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 46.0          # the pickup happens
    await checks.after_node(run, 3, "tips/TipsOn", {})

    path, request = next(item for item in vision.requests if item[0] == "/checks/region")
    assert request["expected"] == "present" and request["check"] == "tips_on_head"
    assert request["reference_at"] == 500.0                                  # the moment the step began
    region = request["region"]
    assert region["upper_mm"][2] - region["lower_mm"][2] == pytest.approx(46.0)
    assert len(request["exclude_boxes"]) == 1                                # the head itself, now
    assert len(request["reference_exclude_boxes"]) >= 1                      # and where it was before
    (event,) = run.events
    assert event["check"] == "step" and event["task_name"] == "tips/TipsOn" and event["decision"] == "pass"
    assert run.holds == []


async def test_after_an_eject_it_looks_where_the_tips_that_were_on_the_head_had_been():
    bravo = TipBravo()
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 39.0
    vision = Vision([tips_finding("ok", expected="absent")])
    checks = step_runner(vision, bravo)
    run = Run()
    await checks.before_node(run, 5, "tips/TipsOff", {})
    bravo._tips_on_head, bravo._attached_tip_length_mm = False, None           # the eject happens
    await checks.after_node(run, 5, "tips/TipsOff", {})
    _, request = next(item for item in vision.requests if item[0] == "/checks/region")
    assert request["expected"] == "absent"
    assert request["region"]["upper_mm"][2] - request["region"]["lower_mm"][2] == pytest.approx(39.0)


async def test_a_failed_pickup_holds_the_run_after_the_step_under_advice():
    bravo = TipBravo()
    run = Run("continue")
    checks = step_runner(Vision([tips_finding("mismatch")]), bravo)
    await checks.before_node(run, 3, "tips/TipsOn", {})
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 46.0
    await checks.after_node(run, 3, "tips/TipsOn", {})
    (hold,) = run.holds
    assert hold["choices"] == ["continue", "retry", "abort"] and hold["node_id"] == 3
    assert "After TipsOn" in hold["message"] and "does not see tips on the head" in hold["message"]
    assert "does not repeat it" in hold["message"]          # checking again looks again; it does not redo the step
    assert [event["type"] for event in run.events] == ["workflow:check", "workflow:check_override"]

    run = Run("abort")
    checks = step_runner(Vision([tips_finding("mismatch")]), bravo)
    await checks.before_node(run, 3, "tips/TipsOn", {})
    with pytest.raises(OperatorCancelled, match="stopped there"):
        await checks.after_node(run, 3, "tips/TipsOn", {})


async def test_record_never_holds_a_step_and_require_holds_on_what_it_could_not_see():
    bravo = TipBravo()
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 46.0
    run = Run()
    checks = step_runner(Vision([tips_finding("mismatch")]), bravo, start_policy="record")
    await checks.before_node(run, 3, "tips/TipsOn", {})
    await checks.after_node(run, 3, "tips/TipsOn", {})
    assert run.holds == [] and run.events[0]["decision"] == "pass"

    run = Run("continue")
    checks = step_runner(Vision([tips_finding("unknown", reason="most of it is outside the picture")]), bravo)
    properties = {"camera_check": "require"}
    await checks.before_node(run, 3, "tips/TipsOn", properties)
    with pytest.raises(OperatorCancelled):
        await checks.after_node(run, 3, "tips/TipsOn", properties)
    assert run.holds[0]["choices"] == ["retry", "abort"]
    assert "could not be checked (most of it is outside the picture)" in run.holds[0]["message"]


async def test_when_there_is_nowhere_to_look_the_answer_is_unknown_without_asking():
    bravo = TipBravo()                      # tips on, but nobody knows how long they are
    bravo._tips_on_head = True
    vision = Vision([tips_finding("ok")])
    run = Run()
    checks = step_runner(vision, bravo, start_policy="record")
    await checks.before_node(run, 3, "tips/TipsOn", {})
    await checks.after_node(run, 3, "tips/TipsOn", {})
    assert not [item for item in vision.requests if item[0] == "/checks/region"]
    (finding,) = run.events[0]["findings"]
    assert finding["verdict"] == "unknown" and "tip length is not known" in finding["reason"]


async def test_after_a_plate_move_the_whole_deck_is_looked_at_again():
    vision = Vision(MISMATCH)
    run = Run("retry")
    vision.answers = [MISMATCH, OK]
    checks = step_runner(vision, TipBravo())
    await checks.before_node(run, 6, "plate/PickPlace", {})
    await checks.after_node(run, 6, "plate/PickPlace", {})
    assert [path for path, _ in vision.requests if path.startswith("/checks")] == ["/checks/deck", "/checks/deck"]
    assert "After PickPlace" in run.holds[0]["message"] and "Position 5: something is there" in run.holds[0]["message"]
    assert [event["decision"] for event in run.events] == ["hold", "pass"]


async def test_a_fault_in_the_check_itself_is_could_not_be_checked_never_a_pass():
    bravo = TipBravo()
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 46.0
    run = Run("abort")
    checks = step_runner(Vision([tips_finding("ok")]), bravo)
    properties = {"camera_check": "require"}
    await checks.before_node(run, 3, "tips/TipsOn", properties)

    async def broken(*args, **kwargs):
        raise RuntimeError("bug in the check")

    checks._step_result = broken
    with pytest.raises(OperatorCancelled):
        await checks.after_node(run, 3, "tips/TipsOn", properties)
    (finding,) = run.events[0]["findings"]
    assert finding["verdict"] == "unknown" and "the check itself failed" in finding["reason"]
    assert run.events[0]["decision"] == "hold"


class Steps:
    """Records where in a run the executor consults its checks."""

    def __init__(self, events, stop_after=None):
        self.events = events
        self.stop_after = stop_after
        self.calls = []

    async def before_run(self, executor, node_id=None):
        self.calls.append(("before_run", len(self.events)))

    async def before_node(self, executor, node_id, node_type, properties):
        self.calls.append(("before", node_type, [event["type"] for event in self.events][-1]))

    async def after_node(self, executor, node_id, node_type, properties, result=None):
        self.calls.append(("after", node_type, "workflow:node_complete" in
                           [event["type"] for event in self.events if event.get("node_id") == node_id]))
        if self.stop_after == node_type:
            raise OperatorCancelled("The check after Home was not accepted, so the run stopped there.")


def step_graph():
    return {"nodes": [{"id": 1, "type": "flow/Start", "properties": {}, "outputs": [{"links": [1]}]},
                      {"id": 2, "type": "system/Home", "properties": {}, "outputs": [{"links": [2]}]},
                      {"id": 3, "type": "system/Home", "properties": {}, "outputs": [{"links": [3]}]},
                      {"id": 4, "type": "flow/End", "properties": {}}],
            "links": [[1, 1, 0, 2, 0, -1], [2, 2, 0, 3, 0, -1], [3, 3, 0, 4, 0, -1]]}


async def _run_steps(stop_after=None, **options):
    events = []
    bravo = Bravo(mode="simulation")
    bravo.connect()
    checks = Steps(events, stop_after)
    options.setdefault("preview_animation", False)
    executor = WorkflowExecutor(bravo, step_graph(), on_event=events.append, run_checks=checks, **options)
    await executor.execute()
    return checks, events


async def test_the_executor_consults_checks_around_each_task_step_and_nowhere_else():
    checks, events = await _run_steps()
    assert [call[:2] for call in checks.calls] == [
        ("before_run", checks.calls[0][1]), ("before", "system/Home"), ("after", "system/Home"),
        ("before", "system/Home"), ("after", "system/Home")]
    # Before a step: after it is announced. After a step: before it is reported complete.
    assert all(call[2] == "workflow:node_start" for call in checks.calls if call[0] == "before")
    assert all(call[2] is False for call in checks.calls if call[0] == "after")
    assert events[-1]["type"] == "workflow:complete"


async def test_stopping_at_a_step_check_ends_the_run_before_the_next_step():
    checks, events = await _run_steps(stop_after="system/Home")
    started = [event["node_id"] for event in events if event["type"] == "workflow:node_start"]
    assert started == [2]                                    # the second Home never began
    assert events[-1]["type"] == "workflow:error" and "stopped there" in events[-1]["error"]


async def test_step_checks_are_never_consulted_in_a_preview():
    checks, events = await _run_steps(preview_animation=True)
    assert checks.calls == [] and events[-1]["type"] == "workflow:complete"


# -- the cameras' view of the deck, for a planner -----------------------------------------


def test_an_observation_says_per_position_what_the_model_holds_and_what_the_cameras_saw():
    result = {"checked_at": 1234.5, "findings": [
        {**finding(2, "ok", "occupied", expected="occupied"), "confidence": 0.9},
        {**finding(5, "mismatch", "occupied"), "confidence": 0.8},
        finding(9, "unknown", reason="hidden behind position 6"),
        {**finding(1, "ok"), "confidence": 0.7},
    ], "cameras": [{"camera": "top", "usable": True, "reason": ""},
                   {"camera": "side", "usable": False, "reason": "its position has not been solved"}]}
    observation = camera_checks.deck_observation(result)
    assert observation["source"] == "camera" and observation["observed_at"] == 1234.5
    assert [position["location"] for position in observation["positions"]] == [1, 2, 5, 9]
    by_location = {position["location"]: position for position in observation["positions"]}
    assert by_location[2] == {"location": 2, "deck_model": "occupied", "deck_model_labware": "Plate",
                              "camera": "occupied", "agrees": True, "confidence": 0.9, "reason": ""}
    assert by_location[5]["agrees"] is False and by_location[5]["camera"] == "occupied"
    # Not seen is not empty: the planner is told it does not know.
    assert by_location[9]["agrees"] is None and by_location[9]["camera"] == "unknown"
    assert by_location[9]["confidence"] == 0.0 and "hidden" in by_location[9]["reason"]
    assert observation["summary"] == {"agree": 2, "disagree": 1, "unknown": 1}
    assert observation["any_camera_took_part"] is True
    assert observation["cameras"][1] == {"camera": "side", "took_part": False,
                                         "reason": "its position has not been solved"}
    assert any("never what is in it" in caveat for caveat in observation["caveats"])
    assert any("approves nothing" in caveat for caveat in observation["caveats"])


def test_an_observation_with_no_camera_is_all_unknown_and_says_so():
    result = {"findings": [finding(n, "unknown", reason="no camera is set up") for n in (1, 2, 3)], "cameras": []}
    observation = camera_checks.deck_observation(result)
    assert observation["any_camera_took_part"] is False
    assert observation["summary"] == {"agree": 0, "disagree": 0, "unknown": 3}
    assert {position["camera"] for position in observation["positions"]} == {"unknown"}


def test_the_planning_agent_can_ask_what_the_cameras_see_and_nothing_more():
    from pybravo.workflow.protocols.mcp_agent import dispatch

    listed = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    tool = next(item for item in listed if item["name"] == "bravo_observe_deck")
    assert tool["annotations"]["readOnlyHint"] is True and tool["annotations"]["destructiveHint"] is False
    assert "never which labware" in tool["description"] and "approves nothing" in tool["description"]

    calls = []

    def fetch(path, payload):
        calls.append((path, payload))
        return {"source": "camera", "positions": []}

    answer = dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "bravo_observe_deck", "arguments": {}}}, fetch)
    assert calls == [("/api/vision/observation", None)]                 # a read, with nothing sent
    assert "camera" in answer["result"]["content"][0]["text"]
    refused = dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "bravo_observe_deck", "arguments": {"location": 5}}}, fetch)
    assert "error" in refused and len(calls) == 1


# -- tips compared with each other after liquid steps --------------------------------------


def uniformity(verdict, reason=""):
    return {"check": "tips_uniformity", "target": "head/tips", "expected": "uniform", "verdict": verdict,
            "observed": {"ok": "uniform", "mismatch": "odd_one_out"}.get(verdict, "unknown"), "reason": reason}


async def test_after_an_aspirate_the_tips_are_compared_with_each_other_and_it_never_holds_the_run():
    bravo = TipBravo()
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 46.0
    odd = uniformity("mismatch", "column 5 does not look like the columns beside it")
    for start_policy, properties in ((None, {}), ("require", {}), ("advise", {"camera_check": "require"})):
        vision = Vision([odd])
        run = Run()                                   # any hold would fail the test: Run has no answers
        checks = step_runner(vision, bravo, start_policy=start_policy)
        await checks.before_node(run, 7, "liquid/Aspirate", properties)
        await checks.after_node(run, 7, "liquid/Aspirate", properties)
        path, request = next(item for item in vision.requests if item[0].startswith("/checks"))
        assert path == "/checks/tip-columns" and len(request["columns"]) == 12
        column = request["columns"][0]
        assert column["upper_mm"][2] - column["lower_mm"][2] == pytest.approx(46.0)
        assert column["upper_mm"][0] - column["lower_mm"][0] == pytest.approx(9.0)
        (event,) = run.events
        assert event["policy"] == "record" and event["decision"] == "pass" and run.holds == []
        assert event["summary"]["mismatch"] == 1 and event["task_name"] == "liquid/Aspirate"


async def test_liquid_steps_are_left_alone_when_step_checks_are_off_or_there_are_no_tips_to_look_at():
    bravo = TipBravo()
    bravo._tips_on_head, bravo._attached_tip_length_mm = True, 46.0
    vision = Vision([uniformity("ok")])
    run = Run()
    checks = step_runner(vision, bravo, start_policy="off")
    await checks.before_node(run, 7, "liquid/Dispense", {})
    await checks.after_node(run, 7, "liquid/Dispense", {})
    assert vision.requests == [] and run.events == []

    no_tips = TipBravo()
    checks = step_runner(vision, no_tips, start_policy="record")
    await checks.before_node(run, 8, "liquid/Aspirate", {})
    await checks.after_node(run, 8, "liquid/Aspirate", {})
    assert vision.requests == []
    assert run.events[0]["findings"][0]["verdict"] == "unknown" and "no tips of known length" in \
        run.events[0]["findings"][0]["reason"]


def test_what_a_tip_comparison_found_is_said_plainly():
    assert camera_checks.describe(uniformity("mismatch", "column 5 does not look like the columns beside it")) == (
        "The tips do not all look alike: column 5 does not look like the columns beside it.")
    assert camera_checks.describe(uniformity("ok")) == "Every column of tips looks like the others."
    assert "could not be compared" in camera_checks.describe(uniformity("unknown", "too dark"))
