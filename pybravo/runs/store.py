"""Run folders on disk.

One folder per run under the runs root (``PYBRAVO_RUNS_DIR``, by default
``~/.pybravo/runs``)::

    <run id>/
        run.json        what the run was, when, and how it ended
        events.jsonl    one event per line, in order
        frames/         single pictures
        clips/          short picture sequences around an incident

Run folders hold pictures of the instrument and the room around it. They are
kept out of the repository on purpose.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RUN_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")
_FILE_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
DEFAULT_MAX_BYTES = 20 * 1024 ** 3
DEFAULT_MAX_AGE_S = 30 * 24 * 3600.0


def runs_root() -> Path:
    """Where run folders live."""
    configured = os.environ.get("PYBRAVO_RUNS_DIR", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".pybravo" / "runs"


def retention_limits() -> tuple[int, float]:
    """The size and age past which the oldest runs are removed; 0 means no limit."""
    def number(name: str, default: float) -> float:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return default
        try:
            return max(0.0, float(raw))
        except ValueError:
            logger.warning("%s=%r is not a number; using %s", name, raw, default)
            return default

    max_gb = number("PYBRAVO_RUNS_MAX_GB", DEFAULT_MAX_BYTES / 1024 ** 3)
    max_days = number("PYBRAVO_RUNS_MAX_DAYS", DEFAULT_MAX_AGE_S / 86400.0)
    return int(max_gb * 1024 ** 3), max_days * 86400.0


def safe_relative_path(relative: str) -> Path:
    """A path inside a run folder, or ValueError for anything that could leave it."""
    parts = str(relative).split("/")
    if not parts or len(parts) > 4 or not all(_FILE_PART.fullmatch(part) for part in parts):
        raise ValueError(f"Not a run file: {relative!r}")
    return Path(*parts)


class Run:
    """One run's folder. Safe to use from several threads."""

    def __init__(self, path: Path, meta: dict[str, Any]) -> None:
        self.path = path
        self.id = str(meta["id"])
        self._meta = dict(meta)
        self._lock = threading.Lock()
        self._events = None

    @property
    def meta(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._meta)

    def update(self, **changes: Any) -> None:
        with self._lock:
            self._meta.update(changes)
            _write_json(self.path / "run.json", self._meta)

    def append_events(self, events: list[dict[str, Any]]) -> None:
        """Add events to the log, in the order given."""
        lines = "".join(_event_line(event) for event in events)
        with self._lock:
            if self._events is None:
                self._events = open(self.path / "events.jsonl", "a", encoding="utf-8")  # noqa: SIM115
            self._events.write(lines)
            self._events.flush()
            self._meta["events"] = int(self._meta.get("events", 0)) + len(events)

    def write_file(self, relative: str, data: bytes) -> str:
        """Store a file in the run folder and return its relative name."""
        target = self.path / safe_relative_path(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        partial.write_bytes(data)
        partial.replace(target)
        return relative

    def finish(self, status: str) -> None:
        with self._lock:
            if self._events is not None:
                self._events.close()
                self._events = None
            self._meta.update(status=status, ended_at=time.time())
            _write_json(self.path / "run.json", self._meta)


class RunStore:
    """Every run folder under one root."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else runs_root()
        self._active: dict[str, Run] = {}
        self._lock = threading.Lock()

    def create(self, **meta: Any) -> Run:
        """Start a run: make its folder and write what is known so far."""
        self.root.mkdir(parents=True, exist_ok=True)
        started = time.time()
        while True:
            run_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(started)) + "-" + secrets.token_hex(2)
            path = self.root / run_id
            try:
                path.mkdir()
                break
            except FileExistsError:
                continue
        run = Run(path, {**meta, "id": run_id, "started_at": started, "ended_at": None,
                         "status": "running", "events": 0})
        run.update()
        with self._lock:
            self._active[run_id] = run
        return run

    def release(self, run: Run) -> None:
        """Forget a finished run; its folder stays."""
        with self._lock:
            self._active.pop(run.id, None)

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._active

    def _path(self, run_id: str) -> Path:
        if not RUN_ID.fullmatch(str(run_id)):
            raise KeyError(run_id)
        path = self.root / run_id
        if not (path / "run.json").is_file():
            raise KeyError(run_id)
        return path

    def get(self, run_id: str) -> dict[str, Any]:
        """A run's record. Raises KeyError for an unknown run."""
        with self._lock:
            active = self._active.get(run_id)
        if active is not None:
            return active.meta
        meta = _read_json(self._path(run_id) / "run.json")
        if meta.get("status") == "running":
            # Its server stopped before the run did.
            meta["status"] = "interrupted"
        return meta

    def list(self, limit: int = 100) -> list[dict[str, Any]]:
        """Runs, newest first."""
        if not self.root.is_dir():
            return []
        # The id only resolves to a second, so runs are ordered by their start
        # time. Ids narrow the search first: they sort by second.
        ids = sorted((entry.name for entry in self.root.iterdir() if RUN_ID.fullmatch(entry.name)), reverse=True)
        runs: list[dict[str, Any]] = []
        for run_id in ids:
            if len(runs) >= limit and run_id[:15] != runs[-1]["id"][:15]:
                break
            try:
                runs.append(self.get(run_id))
            except (KeyError, OSError, ValueError):
                continue
        runs.sort(key=_started, reverse=True)
        return runs[:limit]

    def events(self, run_id: str, after: int = 0, limit: int = 5000,
               types: set[str] | None = None) -> list[dict[str, Any]]:
        """Events with a sequence number above ``after``, oldest first."""
        path = self._path(run_id) / "events.jsonl"
        found: list[dict[str, Any]] = []
        if not path.is_file():
            return found
        with open(path, encoding="utf-8") as lines:
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # a line cut short by a crash
                if int(event.get("run_seq", 0)) <= after:
                    continue
                if types is not None and event.get("type") not in types:
                    continue
                found.append(event)
                if len(found) >= limit:
                    break
        return found

    def file(self, run_id: str, relative: str) -> Path:
        """A stored file. KeyError for an unknown run or file, ValueError for an unsafe name."""
        target = self._path(run_id) / safe_relative_path(relative)
        if not target.is_file():
            raise KeyError(relative)
        return target

    def set_reference(self, run_id: str, reference: bool) -> dict[str, Any]:
        """Make a finished run the reference for its workflow, or stop it being one.

        A workflow has at most one reference per mode: marking a run unmarks
        the others of the same workflow and mode. A run that is still going,
        or that did not complete, cannot be a reference.
        """
        path = self._path(run_id)
        if self.is_active(run_id):
            raise RuntimeError(f"Run {run_id} is still going")
        meta = _read_json(path / "run.json")
        if reference and meta.get("status") != "completed":
            raise ValueError("Only a run that completed can be a reference")
        if reference:
            for other in self.list(limit=10000):
                if (other.get("reference") and other["id"] != run_id
                        and other.get("workflow_id") == meta.get("workflow_id") and other.get("mode") == meta.get("mode")):
                    other_path = self.root / other["id"] / "run.json"
                    other_meta = _read_json(other_path)
                    other_meta["reference"] = False
                    _write_json(other_path, other_meta)
        meta["reference"] = bool(reference)
        _write_json(path / "run.json", meta)
        return meta

    def reference_for(self, workflow_id: Any, mode: Any) -> str | None:
        """The reference run for a workflow and mode, if one is marked."""
        if workflow_id is None:
            return None
        for record in self.list(limit=10000):
            if record.get("reference") and record.get("workflow_id") == workflow_id and record.get("mode") == mode:
                return str(record["id"])
        return None

    def run_dir(self, run_id: str) -> Path:
        """A run's folder. KeyError for an unknown run."""
        return self._path(run_id)

    def delete(self, run_id: str) -> None:
        """Remove a run and everything in it. An active run is refused."""
        path = self._path(run_id)
        if self.is_active(run_id):
            raise RuntimeError(f"Run {run_id} is still going")
        shutil.rmtree(path)

    def prune(self, max_bytes: int | None = None, max_age_s: float | None = None) -> list[str]:
        """Remove the oldest finished runs past the age or total size allowed."""
        default_bytes, default_age = retention_limits()
        max_bytes = default_bytes if max_bytes is None else max_bytes
        max_age_s = default_age if max_age_s is None else max_age_s
        if not self.root.is_dir() or (max_bytes <= 0 and max_age_s <= 0):
            return []
        now = time.time()
        sizes: list[tuple[float, str, int, float]] = []
        for entry in self.root.iterdir():
            if not RUN_ID.fullmatch(entry.name) or not entry.is_dir():
                continue
            size = sum(item.stat().st_size for item in entry.rglob("*") if item.is_file())
            modified = entry.stat().st_mtime
            try:
                started = _started(_read_json(entry / "run.json"))
            except (OSError, ValueError):
                started = modified
            sizes.append((started, entry.name, size, modified))
        sizes.sort(reverse=True)
        removed: list[str] = []
        kept_bytes = 0
        for _, run_id, size, modified in sizes:  # newest first
            too_old = max_age_s > 0 and now - modified > max_age_s
            too_much = max_bytes > 0 and kept_bytes + size > max_bytes
            if (too_old or too_much) and not self.is_active(run_id):
                try:
                    shutil.rmtree(self.root / run_id)
                    removed.append(run_id)
                except OSError as exc:
                    logger.warning("Could not remove old run %s: %s", run_id, exc)
                continue
            kept_bytes += size
        if removed:
            logger.info("Removed %d old run folder(s) past the retention limits", len(removed))
        return removed


def _started(meta: dict[str, Any]) -> float:
    try:
        return float(meta.get("started_at") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _fallback(value: Any) -> Any:
    name = getattr(value, "name", None)
    return name if isinstance(name, str) else str(value)


def _event_line(event: dict[str, Any]) -> str:
    try:
        return json.dumps(event, default=_fallback, separators=(",", ":")) + "\n"
    except (TypeError, ValueError):
        kept = {key: event.get(key) for key in ("type", "run_id", "run_seq", "run_time", "node_id")}
        return json.dumps({**kept, "unreadable": True}, default=str, separators=(",", ":")) + "\n"


def _write_json(path: Path, data: dict[str, Any]) -> None:
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(data, default=_fallback, indent=2), encoding="utf-8")
    partial.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
