"""The run recorder: numbering, timing and storing what happens in a run."""

import threading
import time

from pybravo.runs.recorder import RunRecorder
from pybravo.runs.store import RunStore
from pybravo.state_machine.engine import ErrorAction, TaskError


class NamedTask:
    name = "Tips On"


def _recorder(tmp_path, clock=None):
    store = RunStore(tmp_path)
    run = store.create(kind="workflow", mode="simulate")
    return store, RunRecorder(run, **({"clock": clock} if clock else {}))


def test_events_are_stamped_on_a_copy_and_written_in_order(tmp_path):
    ticks = iter(range(100, 200))
    store, recorder = _recorder(tmp_path, clock=lambda: float(next(ticks)))
    original = {"type": "workflow:node_start", "node_id": 7}
    stamped = recorder.record(original)
    assert original == {"type": "workflow:node_start", "node_id": 7}            # the caller's event is untouched
    assert stamped == {"type": "workflow:node_start", "node_id": 7, "run_id": recorder.run_id,
                       "run_seq": 1, "run_time": 100.0}
    recorder.record({"type": "workflow:node_complete", "node_id": 7})
    recorder.record({"type": "workflow:complete", "status": "ok"})
    assert recorder.close() == "completed"
    events = store.events(recorder.run_id)
    assert [(event["run_seq"], event["type"]) for event in events] == [
        (1, "workflow:node_start"), (2, "workflow:node_complete"), (3, "workflow:complete")]
    assert store.get(recorder.run_id)["status"] == "completed" and store.get(recorder.run_id)["events"] == 3


def test_how_a_run_ended_comes_from_its_last_word(tmp_path):
    for events, expected in (
        ([{"type": "workflow:complete", "status": "ok"}], "completed"),
        ([{"type": "workflow:complete", "status": "aborted"}], "aborted"),
        ([{"type": "workflow:node_start"}, {"type": "workflow:error", "error": "boom"}], "error"),
        ([{"type": "workflow:node_start"}], "interrupted"),
    ):
        store, recorder = _recorder(tmp_path / expected)
        for event in events:
            recorder.record(event)
        assert recorder.close() == expected
        assert store.get(recorder.run_id)["status"] == expected


def test_engine_steps_failures_and_operator_choices_become_events(tmp_path):
    store, recorder = _recorder(tmp_path)
    task = NamedTask()
    recorder.step_started(task, "move_above")
    recorder.step_finished(task, "move_above")
    recorder.step_started(task, "press")
    recorder.step_failed(task, TaskError(message="Tip pickup force not reached", step_name="press"))
    recorder.error_action_chosen(task, "press", ErrorAction.RETRY)
    recorder.close()
    events = [{key: value for key, value in event.items() if not key.startswith("run_")}
              for event in store.events(recorder.run_id)]
    assert events == [
        {"type": "engine:step_start", "task": "Tips On", "step": "move_above"},
        {"type": "engine:step_end", "task": "Tips On", "step": "move_above"},
        {"type": "engine:step_start", "task": "Tips On", "step": "press"},
        {"type": "engine:step_error", "task": "Tips On", "step": "press", "error": "Tip pickup force not reached"},
        {"type": "engine:error_action", "task": "Tips On", "step": "press", "action": "retry"},
    ]


def test_listeners_hear_every_event_and_a_failing_one_changes_nothing(tmp_path):
    store, recorder = _recorder(tmp_path)
    heard = []

    def broken(event):
        raise RuntimeError("listener bug")

    recorder.add_listener(broken)
    recorder.add_listener(heard.append)
    stamped = recorder.record({"type": "workflow:node_start", "node_id": 1})
    assert heard == [stamped]
    recorder.close()
    assert len(store.events(recorder.run_id)) == 1


def test_recording_never_raises_and_never_waits_for_the_disk(tmp_path):
    store, recorder = _recorder(tmp_path)
    release = threading.Event()
    real_append = recorder.run.append_events

    def slow_disk(events):
        release.wait(5)
        real_append(events)

    recorder.run.append_events = slow_disk
    started = time.perf_counter()
    for number in range(200):
        recorder.record({"type": "workflow:positions", "n": number})
    assert time.perf_counter() - started < 0.5        # the disk is stuck; the caller is not
    assert recorder.record(None) is None              # nonsense in, nonsense out, no exception
    release.set()
    recorder.close()
    assert [event["n"] for event in store.events(recorder.run_id)] == list(range(200))

    def failing_disk(events):
        raise OSError("disk full")

    store2, recorder2 = _recorder(tmp_path / "full")
    recorder2.run.append_events = failing_disk
    assert recorder2.record({"type": "workflow:start"})["run_seq"] == 1
    assert recorder2.close() == "interrupted"


def test_events_after_close_are_returned_but_not_stored_and_close_is_repeatable(tmp_path):
    store, recorder = _recorder(tmp_path)
    recorder.record({"type": "workflow:complete", "status": "ok"})
    assert recorder.close() == "completed"
    late = recorder.record({"type": "workflow:positions"})
    assert late == {"type": "workflow:positions"} and len(store.events(recorder.run_id)) == 1
    assert recorder.close() == "completed"


def test_events_from_several_threads_get_distinct_numbers_in_order(tmp_path):
    store, recorder = _recorder(tmp_path)

    def burst(label):
        for number in range(100):
            recorder.record({"type": "workflow:positions", "from": label, "n": number})

    threads = [threading.Thread(target=burst, args=(label,)) for label in "abcd"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    recorder.close()
    numbers = [event["run_seq"] for event in store.events(recorder.run_id)]
    assert numbers == list(range(1, 401))
