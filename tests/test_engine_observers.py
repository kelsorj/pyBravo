"""Passive observers on the task engine.

Observers exist so a run can be recorded. The property these tests protect is
that an observer cannot change what the engine does: with none attached it
behaves exactly as before, and one that misbehaves is ignored.
"""

import asyncio

import pytest

from pybravo.state_machine.engine import (
    ErrorAction,
    StateMachineEngine,
    StateMachineTask,
    TaskStatus,
)


class ScriptedTask(StateMachineTask):
    """Steps that record when they ran; named ones fail a set number of times."""

    def __init__(self, log, failures=None):
        super().__init__("Scripted")
        self.log = log
        self.failures = dict(failures or {})

    def get_steps(self):
        def step(name):
            async def run():
                self.log.append(("step", name))
                if self.failures.get(name, 0) > 0:
                    self.failures[name] -= 1
                    raise RuntimeError(f"{name} failed")
            return run
        return [(name, step(name)) for name in ("approach", "press", "retract")]


class Watcher:
    def __init__(self, log):
        self.log = log

    def step_started(self, task, step_name):
        self.log.append(("observer:start", step_name))

    def step_finished(self, task, step_name):
        self.log.append(("observer:end", step_name))

    def step_failed(self, task, error):
        self.log.append(("observer:error", error.step_name, error.message))

    def error_action_chosen(self, task, step_name, action):
        self.log.append(("observer:action", step_name, action))


class Hostile:
    """An observer that fails every way it can."""

    def step_started(self, task, step_name):
        raise RuntimeError("observer bug")

    def step_finished(self, task, step_name):
        raise ValueError("observer bug")

    step_failed = "not callable"

    def error_action_chosen(self, task, step_name, action):
        raise KeyError("observer bug")


def _engine(log, observers=(), on_error="record"):
    engine = StateMachineEngine()
    engine.set_step_handler(lambda task_name, step_name: log.append(("handler:step", step_name)))
    engine.set_completion_handler(lambda task: log.append(("handler:complete", task.name)))
    if on_error == "record":
        engine.set_error_handler(lambda error: log.append(("handler:error", error.step_name)))
    for observer in observers:
        engine.add_observer(observer)
    return engine


async def _run(engine, task, actions=()):
    """Run a task, answering each operator prompt with the next action."""
    running = asyncio.ensure_future(engine.execute(task))
    for action in actions:
        while not engine.awaiting_error_action:
            if running.done():
                break
            await asyncio.sleep(0)
        assert engine.resolve_error(action)
        await asyncio.sleep(0)
    return await running


def _without_observer_lines(log):
    return [entry for entry in log if not entry[0].startswith("observer:")]


@pytest.mark.parametrize("failures, actions", [
    ({}, []),
    ({"press": 1}, [ErrorAction.RETRY]),
    ({"press": 1}, [ErrorAction.IGNORE]),
    ({"press": 1}, [ErrorAction.ABORT]),
    ({"approach": 2, "retract": 1}, [ErrorAction.RETRY, ErrorAction.RETRY, ErrorAction.IGNORE]),
])
async def test_the_engine_does_exactly_the_same_with_and_without_observers(failures, actions):
    plain_log, watched_log, hostile_log = [], [], []
    plain_task = ScriptedTask(plain_log, failures)
    watched_task = ScriptedTask(watched_log, failures)
    hostile_task = ScriptedTask(hostile_log, failures)

    await _run(_engine(plain_log), plain_task, actions)
    await _run(_engine(watched_log, [Watcher(watched_log)]), watched_task, actions)
    await _run(_engine(hostile_log, [Hostile(), object()]), hostile_task, actions)

    assert _without_observer_lines(watched_log) == plain_log
    assert hostile_log == plain_log
    assert watched_task.status == hostile_task.status == plain_task.status
    assert watched_task._current_step_index == hostile_task._current_step_index == plain_task._current_step_index


async def test_observers_see_each_step_start_and_end_around_the_step():
    log = []
    await _run(_engine(log, [Watcher(log)]), ScriptedTask(log))
    assert log == [
        ("observer:start", "approach"), ("step", "approach"), ("observer:end", "approach"), ("handler:step", "approach"),
        ("observer:start", "press"), ("step", "press"), ("observer:end", "press"), ("handler:step", "press"),
        ("observer:start", "retract"), ("step", "retract"), ("observer:end", "retract"), ("handler:step", "retract"),
        ("handler:complete", "Scripted"),
    ]


async def test_observers_see_a_failure_before_the_error_handler_and_then_the_operators_choice():
    log = []
    task = ScriptedTask(log, {"press": 1})
    await _run(_engine(log, [Watcher(log)]), task, [ErrorAction.RETRY])
    middle = log[log.index(("observer:start", "press")):log.index(("observer:start", "retract"))]
    assert middle == [
        ("observer:start", "press"), ("step", "press"),
        ("observer:error", "press", "press failed"), ("handler:error", "press"),
        ("observer:action", "press", ErrorAction.RETRY),
        ("observer:start", "press"), ("step", "press"), ("observer:end", "press"), ("handler:step", "press"),
    ]
    assert task.status == TaskStatus.COMPLETED


async def test_an_error_handler_that_raises_on_purpose_still_stops_the_task():
    """Reviewed runs fail closed by raising from the error handler. Observers must not soften that."""
    for observers in ([], [Hostile()], [Watcher([])]):
        log = []
        engine = _engine(log, observers, on_error=None)

        def fail_closed(error):
            raise RuntimeError("reviewed run: stop")

        engine.set_error_handler(fail_closed)
        task = ScriptedTask(log, {"press": 1})
        with pytest.raises(RuntimeError, match="reviewed run: stop"):
            await engine.execute(task)
        assert task.status == TaskStatus.FAILED and log == [("step", "approach"), ("handler:step", "approach"),
                                                            ("step", "press")]


async def test_with_no_error_handler_the_failure_is_raised_as_before_and_observers_still_saw_it():
    log = []
    engine = _engine(log, [Watcher(log)], on_error=None)
    with pytest.raises(RuntimeError, match="press failed"):
        await engine.execute(ScriptedTask(log, {"press": 1}))
    assert ("observer:error", "press", "press failed") in log and not engine.is_busy


async def test_an_observer_is_added_once_and_can_be_removed():
    log = []
    watcher = Watcher(log)
    engine = _engine(log, [watcher, watcher])
    await _run(engine, ScriptedTask(log))
    assert log.count(("observer:start", "approach")) == 1

    engine.remove_observer(watcher)
    engine.remove_observer(watcher)        # removing twice is harmless
    log.clear()
    await _run(engine, ScriptedTask(log))
    assert not [entry for entry in log if entry[0].startswith("observer:")]
