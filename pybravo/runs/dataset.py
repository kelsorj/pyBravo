"""A run's pictures with what the software believed when each was taken.

Every picture of a run is stored beside an event log that says which step was
running, whether tips were believed to be on the head, what a camera check
expected and found, and what the operator chose when asked. Put together,
that is a labelled set of pictures that cost nobody any labelling: the raw
material for tuning the checks on this lab's own deck, or for training a
detector later.

The labels are what the software *believed*, which is not always what was
true. Where an operator overrode a check, or a step failed, the record says
so, and those are the most valuable pictures in the set.
"""

from __future__ import annotations

from typing import Any

from pybravo.runs.store import RunStore

CAVEAT = ("Labels are what the software believed when each picture was taken, not verified facts. "
          "Pictures may show people and the room: treat an export as you would the run folder.")


def run_dataset(store: RunStore, run_id: str) -> dict[str, Any]:
    """Every stored picture of a run with its labels. Raises KeyError for an unknown run."""
    record = store.get(run_id)
    events = store.events(run_id, limit=1_000_000)
    by_seq = {event.get("run_seq"): event for event in events}
    pictures: list[dict[str, Any]] = []
    tips_on_head: bool | None = None
    tasks: dict[Any, str] = {}
    step_failed: dict[Any, str] = {}
    last_action: dict[int, str] = {}

    # What the operator chose after each failure, keyed by the failure's event.
    pending_error: int | None = None
    for event in events:
        if event.get("type") == "engine:step_error":
            pending_error = event.get("run_seq")
        elif event.get("type") == "engine:error_action" and pending_error is not None:
            last_action[pending_error] = str(event.get("action") or "")
            pending_error = None
        elif event.get("type") in ("workflow:task_aborted", "workflow:script_error"):
            step_failed[event.get("node_id")] = str(event.get("error") or "")

    for event in events:
        kind = event.get("type")
        if kind in ("workflow:start", "workflow:runtime_state"):
            state = event.get("runtime_state") if kind == "workflow:start" else event
            if isinstance(state, dict) and "tips_on_head" in state:
                tips_on_head = bool(state["tips_on_head"])
        elif kind == "workflow:tips_change" and "tips_on_head" in event:
            tips_on_head = bool(event["tips_on_head"])
        elif kind == "workflow:node_start":
            tasks[event.get("node_id")] = str(event.get("task_name") or "")
        elif kind == "workflow:evidence" and event.get("kind") == "snapshot":
            source = by_seq.get(event.get("for_seq")) or {}
            labels: dict[str, Any] = {
                "task": event.get("task_name") or tasks.get(event.get("node_id"), ""),
                "phase": event.get("phase"),
                "tips_on_head_believed": tips_on_head,
            }
            if event.get("phase") == "incident":
                labels["incident"] = str(source.get("error") or "")
                labels["operator_action"] = last_action.get(source.get("run_seq"))
            if event.get("node_id") in step_failed and event.get("phase") == "end":
                labels["step_failed"] = step_failed[event.get("node_id")]
            pictures.append({
                "file": event.get("file"), "kind": "snapshot", "camera": event.get("camera"),
                "captured_at": event.get("captured_at"), "offset_ms": event.get("offset_ms"),
                "node_id": event.get("node_id"), "run_seq": event.get("run_seq"), "labels": labels,
            })
        elif kind == "workflow:check":
            overridden = _overridden(events, event)
            for picture in event.get("pictures") or []:
                findings = [
                    {key: finding.get(key) for key in ("check", "target", "location", "expected", "observed",
                                                       "verdict", "confidence", "change", "reason", "region_px")}
                    for finding in event.get("findings") or []
                    if finding.get("camera") in (picture.get("camera"), None)
                ]
                pictures.append({
                    "file": picture.get("file"), "kind": "check", "camera": picture.get("camera"),
                    "captured_at": None, "node_id": event.get("node_id"), "run_seq": event.get("run_seq"),
                    "labels": {
                        "check": event.get("check"), "task": event.get("task_name") or "",
                        "policy": event.get("policy"), "decision": event.get("decision"),
                        # The operator looked and ran anyway: either the camera was wrong or
                        # they accepted the difference. Worth a human look either way.
                        "operator_ran_anyway": overridden,
                        "tips_on_head_believed": tips_on_head,
                        "findings": findings,
                    },
                })
    return {
        "run": {key: record.get(key) for key in ("id", "mode", "workflow_id", "workflow_name", "profile",
                                                 "controller_type", "started_at", "ended_at", "status", "reference")},
        "pictures": [picture for picture in pictures if picture["file"]],
        "caveat": CAVEAT,
    }


def _overridden(events: list[dict[str, Any]], check: dict[str, Any]) -> bool:
    """Whether the next thing after this check was the operator choosing to run anyway."""
    after = False
    for event in events:
        if event is check:
            after = True
            continue
        if not after:
            continue
        if event.get("type") == "workflow:check_override":
            return True
        if event.get("type") in ("workflow:check", "workflow:node_start", "workflow:node_complete",
                                 "workflow:error", "workflow:complete"):
            return False
    return False
