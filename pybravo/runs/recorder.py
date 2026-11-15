"""Turns what happens during a run into a numbered, timed event log.

The recorder is called from the code that runs the instrument, so it does
the least it can there: number the event, note the time, hand it to a queue.
A thread of its own writes the queue to disk. Nothing here raises into the
caller.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from pybravo.runs.store import Run

logger = logging.getLogger(__name__)

_STOP = object()
# How a run ended, from the last event that says so.
_ENDINGS = {"workflow:error": "error"}


class RunRecorder:
    """Stamps events with the run id, a sequence number and the time, and stores them.

    It is also a task-engine observer: step starts, ends, failures and the
    operator's choices are recorded as ``engine:*`` events.
    """

    def __init__(self, run: Run, clock: Callable[[], float] = time.time) -> None:
        self.run = run
        self.run_id = run.id
        self._clock = clock
        self._lock = threading.Lock()
        self._seq = 0
        self._closed = False
        self._ending: str | None = None
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._writer = threading.Thread(target=self._write, name=f"run-{run.id}", daemon=True)
        self._writer.start()

    def add_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        """Call ``listener`` with every stamped event. It must return at once."""
        self._listeners.append(listener)

    def record(self, event: dict[str, Any]) -> dict[str, Any]:
        """Stamp a copy of ``event``, queue it for writing and return the copy.

        The event passed in is not changed. If recording has failed or
        finished, the copy is still returned so callers can carry on.
        """
        try:
            stamped = dict(event)
        except Exception:
            return event
        try:
            with self._lock:
                if self._closed:
                    return stamped
                self._seq += 1
                stamped.update(run_id=self.run_id, run_seq=self._seq, run_time=self._clock())
                self._queue.put(stamped)
            kind = stamped.get("type")
            if kind == "workflow:complete":
                self._ending = "aborted" if stamped.get("status") == "aborted" else "completed"
            elif kind in _ENDINGS:
                self._ending = _ENDINGS[kind]
            for listener in list(self._listeners):
                try:
                    listener(stamped)
                except Exception:
                    logger.exception("Run %s: a listener failed on %s", self.run_id, kind)
        except Exception:
            logger.exception("Run %s: could not record an event", self.run_id)
        return stamped

    # -- task-engine observer -------------------------------------------------

    def step_started(self, task: Any, step_name: str) -> None:
        self.record({"type": "engine:step_start", "task": _name(task), "step": step_name})

    def step_finished(self, task: Any, step_name: str) -> None:
        self.record({"type": "engine:step_end", "task": _name(task), "step": step_name})

    def step_failed(self, task: Any, error: Any) -> None:
        self.record({"type": "engine:step_error", "task": _name(task),
                     "step": getattr(error, "step_name", None), "error": str(getattr(error, "message", error))})

    def error_action_chosen(self, task: Any, step_name: str, action: Any) -> None:
        self.record({"type": "engine:error_action", "task": _name(task), "step": step_name,
                     "action": str(getattr(action, "name", action)).lower()})

    # -------------------------------------------------------------------------

    def close(self, status: str | None = None, timeout_s: float = 5.0) -> str:
        """Write what is queued and mark the run finished. Returns how it ended."""
        with self._lock:
            if self._closed:
                return self.run.meta.get("status", "interrupted")
            self._closed = True
            self._queue.put(_STOP)
        self._writer.join(timeout_s)
        ending = status or self._ending or "interrupted"
        try:
            self.run.finish(ending)
        except Exception:
            logger.exception("Run %s: could not write how it ended", self.run_id)
        return ending

    def _write(self) -> None:
        while True:
            batch = [self._queue.get()]
            while True:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            stop = _STOP in batch
            events = [item for item in batch if item is not _STOP]
            if events:
                try:
                    self.run.append_events(events)
                except Exception:
                    logger.exception("Run %s: could not write %d event(s)", self.run_id, len(events))
            if stop:
                return


def _name(task: Any) -> str:
    return str(getattr(task, "name", task))
