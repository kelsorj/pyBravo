"""One run being recorded: its folder, its event log and its pictures.

This is the only piece the server touches. Starting a session can fail (a
full disk, say); the caller treats that as "this run is not recorded" and
runs it anyway. Once started, nothing a session does can delay or stop the
run it records.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from pybravo.runs.evidence import EvidenceCollector
from pybravo.runs.recorder import RunRecorder
from pybravo.runs.store import RunStore

logger = logging.getLogger(__name__)


class RunSession:
    """Records one run from start to finish."""

    def __init__(
        self,
        store: RunStore,
        meta: dict[str, Any],
        *,
        engine: Any = None,
        vision_client: Callable[[], Any] | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._store = store
        self._engine = engine
        self._finished = False
        self.run = store.create(**meta)
        self.run_id = self.run.id
        self.recorder = RunRecorder(self.run)
        self.evidence: EvidenceCollector | None = None
        if vision_client is not None:
            self.evidence = EvidenceCollector(self.recorder, vision_client,
                                              mode=str(meta.get("mode") or "execute"), emit=emit)
            self.recorder.add_listener(self.evidence.on_event)
        if engine is not None:
            engine.add_observer(self.recorder)

    def record(self, event: dict[str, Any]) -> dict[str, Any]:
        """Stamp and store an event; returns the stamped copy."""
        return self.recorder.record(event)

    def finish(self) -> None:
        """The run is over. Returns at once; pictures still owed are taken in the background."""
        if self._finished:
            return
        self._finished = True
        if self._engine is not None:
            try:
                self._engine.remove_observer(self.recorder)
            except Exception:
                logger.exception("Run %s: could not stop watching the engine", self.run_id)
        if self.evidence is not None:
            self.evidence.finish(then=self._close)
        else:
            threading.Thread(target=self._close, name=f"run-close-{self.run_id}", daemon=True).start()

    def _close(self) -> None:
        try:
            status = self.recorder.close()
            logger.info("Run %s finished: %s", self.run_id, status)
        finally:
            self._store.release(self.run)

    def wait_closed(self, timeout_s: float = 30.0) -> None:
        """Block until the run's record is complete. For tests and shutdown."""
        deadline = time.monotonic() + timeout_s
        if self.evidence is not None:
            self.evidence.join(timeout_s)
        while self._store.is_active(self.run_id) and time.monotonic() < deadline:
            time.sleep(0.01)


def start_session(store: RunStore, meta: dict[str, Any], **options: Any) -> RunSession | None:
    """Start recording a run, or return None (and log why) if that is not possible."""
    try:
        try:
            store.prune()
        except Exception:
            logger.exception("Could not clear old run folders")
        return RunSession(store, meta, **options)
    except Exception:
        logger.exception("This run will not be recorded")
        return None
