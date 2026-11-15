"""Pictures of a run, taken from the cameras as it happens.

The collector listens to a run's events and, on a thread of its own, asks the
vision service for the frame nearest each moment of interest:

- one picture when each workflow step starts and one when it ends;
- a clip of the seconds before and after anything that went wrong.

It is evidence, not a check. It never waits on, or raises into, the code
running the instrument: an event is queued and the caller carries on. When a
camera or the vision service cannot be reached, the run is unaffected and one
"evidence gap" event is recorded for the outage.

A camera's clock offset and frame rate limit how close a picture is to the
moment asked for. Each picture records its offset.
"""

from __future__ import annotations

import io
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from pybravo.runs.recorder import RunRecorder
from pybravo.vision.mjpeg import MjpegReader, boundary_from_content_type

logger = logging.getLogger(__name__)

# Cameras that play back or draw pictures rather than look at the instrument.
PLAYBACK_KINDS = frozenset({"synthetic", "static", "replay"})

SNAPSHOT_EVENTS = {"workflow:node_start": "start", "workflow:node_complete": "end"}
INCIDENT_EVENTS = frozenset({"engine:step_error", "workflow:task_aborted", "workflow:script_error", "workflow:error"})

_FINISH = object()


def cameras_for(mode: str, cameras: list[dict[str, Any]]) -> list[str]:
    """Which cameras may give evidence for a run in ``mode``.

    A real camera is never recorded as evidence of a simulated run, and a
    playback camera is never recorded as evidence of a real one.
    """
    chosen = []
    for camera in cameras:
        if not camera.get("enabled", True):
            continue
        playback = camera.get("kind") in PLAYBACK_KINDS
        if playback == (mode == "simulate"):
            chosen.append(str(camera["id"]))
    return chosen


class EvidenceCollector:
    """Saves pictures and incident clips for one run."""

    def __init__(
        self,
        recorder: RunRecorder,
        client: Callable[[], Any],
        *,
        mode: str,
        emit: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.time,
        clip_before_s: float = 20.0,
        clip_after_s: float = 10.0,
        buffer_s: float = 25.0,
        max_backlog: int = 200,
        camera_refresh_s: float = 30.0,
    ) -> None:
        self._recorder = recorder
        self._run = recorder.run
        self._client = client
        self._mode = mode
        self._emit = emit
        self._clock = clock
        self._clip_before_s = clip_before_s
        self._clip_after_s = clip_after_s
        self._buffer_s = buffer_s
        self._max_backlog = max_backlog
        self._camera_refresh_s = camera_refresh_s

        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._backlog = 0
        self._backlog_lock = threading.Lock()
        self._cameras: list[str] = []
        self._cameras_read_at = float("-inf")
        self._in_gap: dict[str, bool] = {}
        self._last_saved: dict[str, tuple[int, str]] = {}
        self._node_tasks: dict[Any, str] = {}
        self._pending_clip: dict[str, Any] | None = None
        self._counts = {"snapshots": 0, "clips": 0, "missed": 0}
        self._then: Callable[[], None] | None = None
        self._thread = threading.Thread(target=self._work, name=f"evidence-{recorder.run_id}", daemon=True)
        self._thread.start()

    # -- called from the run's own thread: must return at once ----------------

    def on_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind not in SNAPSHOT_EVENTS and kind not in INCIDENT_EVENTS:
            return
        with self._backlog_lock:
            if self._backlog >= self._max_backlog and kind in SNAPSHOT_EVENTS:
                # The cameras are far behind. Dropping pictures is the only
                # choice that cannot grow without limit.
                self._counts["missed"] += 1
                return
            self._backlog += 1
        self._jobs.put(event)

    def finish(self, then: Callable[[], None] | None = None) -> None:
        """Take what is still owed, then call ``then``. Returns at once."""
        self._then = then
        self._jobs.put(_FINISH)

    def join(self, timeout_s: float | None = None) -> None:
        self._thread.join(timeout_s)

    @property
    def counts(self) -> dict[str, int]:
        return dict(self._counts)

    # -- the collector's own thread --------------------------------------------

    def _work(self) -> None:
        try:
            while True:
                wait = None
                if self._pending_clip is not None:
                    wait = max(0.0, self._pending_clip["due"] - self._clock())
                try:
                    job = self._jobs.get(timeout=wait)
                except queue.Empty:
                    self._finish_clip()
                    continue
                if job is _FINISH:
                    self._finish_clip(now=True)
                    return
                with self._backlog_lock:
                    self._backlog -= 1
                try:
                    self._handle(job)
                except Exception:
                    logger.exception("Run %s: evidence for %s failed", self._run.id, job.get("type"))
        finally:
            try:
                self._run.update(evidence=self.counts)
            except Exception:
                logger.exception("Run %s: could not write the evidence counts", self._run.id)
            if self._then is not None:
                try:
                    self._then()
                except Exception:
                    logger.exception("Run %s: could not close the run", self._run.id)

    def _handle(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        moment = float(event.get("run_time") or self._clock())
        if kind == "workflow:node_start":
            self._node_tasks[event.get("node_id")] = str(event.get("task_name") or "")
        if kind in SNAPSHOT_EVENTS:
            # The last node of a run is one moment: its start picture is the
            # state the run ended in, and a second one would add nothing.
            ends_run = self._node_tasks.get(event.get("node_id")) == "flow/End"
            if not (ends_run and kind == "workflow:node_complete"):
                self._snapshot(event, moment, SNAPSHOT_EVENTS[kind])
            return
        # Something went wrong: a picture now, and a clip around it.
        self._snapshot(event, moment, "incident")
        self._start_clip(event, moment)

    def _camera_ids(self) -> list[str]:
        now = self._clock()
        if now - self._cameras_read_at < self._camera_refresh_s:
            return self._cameras
        self._cameras_read_at = now
        try:
            listed = self._client().request_json("/cameras", method="GET", timeout=2.0)
            self._cameras = cameras_for(self._mode, list(listed.get("cameras") or []))
            self._gap_over("*")
        except Exception as exc:
            self._cameras = []
            self._cameras_read_at = now - self._camera_refresh_s + min(5.0, self._camera_refresh_s)  # ask again soon
            self._gap("*", f"vision service unavailable: {exc}")
        return self._cameras

    def _snapshot(self, event: dict[str, Any], moment: float, phase: str) -> None:
        if self._clock() - moment > self._buffer_s:
            # The cameras' buffers no longer hold this moment; a later frame
            # passed off as this one would be worse than none.
            self._counts["missed"] += 1
            return
        for camera in self._camera_ids():
            query = urlencode({"at": f"{moment:.6f}", "wait_ms": 250, "max_stale_ms": 2000})
            try:
                jpeg, _, headers = self._client().request_raw(f"/cameras/{camera}/frame?{query}", timeout=3.0)
            except Exception as exc:
                self._counts["missed"] += 1
                self._gap(camera, str(exc))
                continue
            self._gap_over(camera)
            found = {name.lower(): value for name, value in headers.items()}
            frame_seq = _number(found.get("x-frame-seq"), int, -1)
            captured_at = _number(found.get("x-captured-at"), float, moment)
            previous = self._last_saved.get(camera)
            if previous is not None and previous[0] == frame_seq and frame_seq >= 0:
                name = previous[1]  # the same frame as the last picture: point at it
            else:
                name = self._run.write_file(f"frames/{int(event.get('run_seq') or 0):06d}-{camera}.jpg", jpeg)
                self._last_saved[camera] = (frame_seq, name)
            self._counts["snapshots"] += 1
            self._announce({
                "type": "workflow:evidence", "kind": "snapshot", "phase": phase, "camera": camera,
                "node_id": event.get("node_id"), "task_name": self._node_tasks.get(event.get("node_id"), ""),
                "for_seq": event.get("run_seq"), "for_type": event.get("type"),
                "file": name, "captured_at": captured_at,
                "offset_ms": round((captured_at - moment) * 1000.0),
            })

    def _start_clip(self, event: dict[str, Any], moment: float) -> None:
        pending = self._pending_clip
        if pending is not None:
            # A second failure while a clip is open: keep the same clip going.
            pending["end"] = min(moment + self._clip_after_s, pending["start_moment"] + 60.0)
            pending["due"] = pending["end"] + 0.5
            return
        name = f"clips/{int(event.get('run_seq') or 0):06d}"
        self._pending_clip = {
            "name": name, "event": event, "start_moment": moment, "frames": {},
            "end": moment + self._clip_after_s, "due": moment + self._clip_after_s + 0.5,
        }
        # The part before the incident is fetched now, while the cameras still hold it.
        self._fetch_clip_part(self._pending_clip, moment - self._clip_before_s, moment)

    def _fetch_clip_part(self, clip: dict[str, Any], start: float, end: float) -> None:
        if end <= start:
            return
        for camera in self._camera_ids():
            query = urlencode({"start": f"{start:.6f}", "end": f"{end:.6f}"})
            try:
                body, content_type, _ = self._client().request_raw(f"/cameras/{camera}/clip?{query}", timeout=10.0)
                parts = list(MjpegReader(io.BytesIO(body), boundary_from_content_type(content_type)))
            except Exception as exc:
                self._gap(camera, str(exc))
                continue
            self._gap_over(camera)
            saved = clip["frames"].setdefault(camera, [])
            for part in parts:
                captured_at = part.timestamp if part.timestamp is not None else start
                if saved and captured_at <= saved[-1]["captured_at"]:
                    continue
                file_name = self._run.write_file(f"{clip['name']}/{camera}/{len(saved):05d}.jpg", part.jpeg)
                saved.append({"file": file_name, "captured_at": captured_at, "seq": part.seq})

    def _finish_clip(self, now: bool = False) -> None:
        clip = self._pending_clip
        if clip is None:
            return
        self._pending_clip = None
        moment = clip["start_moment"]
        end = min(clip["end"], self._clock()) if now else clip["end"]
        self._fetch_clip_part(clip, moment, end)
        for camera, frames in clip["frames"].items():
            if not frames:
                continue
            index = {
                "camera": camera, "incident_at": moment, "for_seq": clip["event"].get("run_seq"),
                "start": frames[0]["captured_at"], "end": frames[-1]["captured_at"], "frames": frames,
            }
            index_name = self._run.write_file(f"{clip['name']}/{camera}/index.json",
                                              json.dumps(index, separators=(",", ":")).encode("utf-8"))
            self._counts["clips"] += 1
            self._announce({
                "type": "workflow:evidence", "kind": "clip", "camera": camera,
                "node_id": clip["event"].get("node_id"), "for_seq": clip["event"].get("run_seq"),
                "for_type": clip["event"].get("type"), "file": index_name, "frames": len(frames),
                "incident_at": moment, "start": index["start"], "end": index["end"],
            })

    def _gap(self, camera: str, reason: str) -> None:
        if self._in_gap.get(camera):
            return
        self._in_gap[camera] = True
        logger.warning("Run %s: no pictures from %s: %s", self._run.id,
                       "any camera" if camera == "*" else f"camera {camera}", reason)
        self._announce({"type": "workflow:evidence_gap", "camera": camera, "reason": reason[:300]})

    def _gap_over(self, camera: str) -> None:
        if self._in_gap.pop(camera, False):
            self._announce({"type": "workflow:evidence_resumed", "camera": camera})

    def _announce(self, event: dict[str, Any]) -> None:
        stamped = self._recorder.record(event)
        if self._emit is not None:
            try:
                self._emit(stamped)
            except Exception:
                logger.debug("Run %s: could not announce %s", self._run.id, event.get("type"), exc_info=True)


def _number(text: Any, kind: type, default: Any) -> Any:
    try:
        return kind(text)
    except (TypeError, ValueError):
        return default
