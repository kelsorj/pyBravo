"""What to do about what the cameras see: the policy side of camera checks.

The vision service looks at pictures and returns findings. This module decides
what a finding means for a run, from a policy stored in the workflow:

``off``      the check is not made.
``record``   it is made and recorded; the run is never held.
``advise``   a clear mismatch holds the run until the operator has looked and
             chosen to go on, check again, or stop. Anything the cameras could
             not judge is recorded and does not hold the run.
``require``  the run goes on only when every position was seen and matched. A
             mismatch, a position that could not be judged, or cameras that
             cannot be reached all hold the run, and the operator cannot wave
             it through: only check again or stop.

Cameras are assistive. A check can hold a run or let it stop; it can never
start a move, skip a step, or stand in for an instrument sensor. Thresholds
behind the findings were set on rendered pictures, so the default is advice.

The policy lives in the Start node's properties, which a protocol approval
covers: loosening or tightening it changes the approved workflow.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from pybravo.web import vision_scene
from pybravo.web.vision_routes import vision_call
from pybravo.workflow.executor import OperatorCancelled

logger = logging.getLogger(__name__)

POLICIES = ("off", "record", "advise", "require")
DEFAULT_POLICY = "advise"
DECK_POLICY_PROPERTY = "deck_check"

# How tall a space above an empty pad is examined: where a plate would be.
EMPTY_REGION_HEIGHT_MM = 15.0
REGION_INSET_MM = 5.0


def start_node(graph_data: dict[str, Any]) -> dict[str, Any] | None:
    for node in (graph_data or {}).get("nodes", []) or []:
        if isinstance(node, dict) and node.get("type") == "flow/Start":
            return node
    return None


def deck_policy(graph_data: dict[str, Any]) -> str:
    """The deck check policy a workflow asks for; the default when it does not say."""
    node = start_node(graph_data)
    value = str(((node or {}).get("properties") or {}).get(DECK_POLICY_PROPERTY) or "").strip().lower()
    return value if value in POLICIES else DEFAULT_POLICY


def deck_check_request(bravo: Any, positions: dict[str, float] | None = None) -> dict[str, Any]:
    """What the vision service is asked: each position, whether it should be occupied, and where to look."""
    scene = vision_scene.expected_scene(bravo)
    pads = {box["location"]: box for box in scene["boxes"] if box["kind"] == "pad"}
    labware: dict[int, list[dict[str, Any]]] = {}
    for box in scene["boxes"]:
        if box["kind"] == "labware":
            labware.setdefault(box["location"], []).append(box)
    locations = []
    for location, pad in sorted(pads.items()):
        stack = labware.get(location) or []
        top = pad["upper_mm"][2]
        if stack:
            lower = [min(box["lower_mm"][axis] for box in stack) for axis in range(3)]
            upper = [max(box["upper_mm"][axis] for box in stack) for axis in range(3)]
            label = " on ".join(box["label"] for box in reversed(stack))
        else:
            lower = [pad["lower_mm"][0] + REGION_INSET_MM, pad["lower_mm"][1] + REGION_INSET_MM, top]
            upper = [pad["upper_mm"][0] - REGION_INSET_MM, pad["upper_mm"][1] - REGION_INSET_MM,
                     top + EMPTY_REGION_HEIGHT_MM]
            label = ""
        locations.append({"location": location, "expected_occupied": bool(stack), "label": label,
                          "region": {"lower_mm": lower, "upper_mm": upper}})
    head = vision_scene.head_boxes(positions or {}, scene["head"])
    return {"locations": locations, "exclude_boxes": [{"lower_mm": box["lower_mm"], "upper_mm": box["upper_mm"]}
                                                       for box in head]}


def summarise(findings: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"ok": 0, "mismatch": 0, "unknown": 0}
    for finding in findings:
        counts[finding.get("verdict") if finding.get("verdict") in counts else "unknown"] += 1
    return counts


def decide(policy: str, findings: list[dict[str, Any]]) -> str:
    """``pass`` or ``hold`` for a set of findings under a policy."""
    counts = summarise(findings)
    if policy in ("off", "record"):
        return "pass"
    if policy == "advise":
        return "hold" if counts["mismatch"] else "pass"
    # require: everything must have been seen and matched. No findings at all
    # means nothing was checked, which is not a pass.
    return "pass" if findings and not counts["mismatch"] and not counts["unknown"] else "hold"


def describe(finding: dict[str, Any]) -> str:
    """One finding in words an operator can act on."""
    place = f"Position {finding.get('location')}"
    expected = finding.get("expected_label") or ("labware" if finding.get("expected") == "occupied" else "nothing")
    if finding.get("verdict") == "mismatch":
        if finding.get("observed") == "occupied":
            return f"{place}: something is there. The deck model has nothing in it."
        return f"{place}: looks empty. The deck model has {expected} there."
    if finding.get("verdict") == "unknown":
        return f"{place}: could not be checked ({finding.get('reason') or 'no reason given'})."
    return f"{place}: as expected."


def hold_message(policy: str, findings: list[dict[str, Any]]) -> str:
    problems = [describe(finding) for finding in findings if finding.get("verdict") == "mismatch"]
    unknowns = [describe(finding) for finding in findings if finding.get("verdict") == "unknown"]
    lines = (["The camera's view of the deck does not match what this run expects."] if problems
             else ["The deck could not be fully checked by camera before this run."])
    lines += problems
    if policy == "require":
        lines += unknowns
        lines.append("This workflow requires the deck check to pass. Put the deck right and check again, or stop the run.")
    else:
        if unknowns:
            lines.append(f"{len(unknowns)} other position(s) could not be checked.")
        lines.append("Look at the deck itself before choosing. The camera can be wrong.")
    return "\n".join(lines)


class CameraCheckRunner:
    """Runs camera checks for one workflow run and applies the workflow's policy."""

    def __init__(self, *, graph_data: dict[str, Any], bravo: Any, client: Callable[[], Any],
                 save_picture: Callable[[str, bytes], str | None] | None = None) -> None:
        self._graph = graph_data
        self._bravo = bravo
        self._client = client
        self._save_picture = save_picture
        self._count = 0

    async def _ask(self, request: dict[str, Any]) -> dict[str, Any]:
        """The vision service's findings, or all-unknown findings when it cannot be reached."""
        try:
            return await vision_call(self._client().request_json, "/checks/deck", method="POST",
                                     payload=request, timeout=15.0)
        except Exception as exc:
            logger.warning("Deck check could not reach the vision service: %s", exc)
            return {"cameras": [], "error": str(exc), "findings": [{
                "check": "deck_occupancy", "target": f"deck/{entry['location']}", "location": entry["location"],
                "camera": None, "cameras": [], "expected": "occupied" if entry["expected_occupied"] else "empty",
                "expected_label": entry.get("label") or "", "observed": "unknown", "verdict": "unknown",
                "confidence": 0.0, "change": None, "region_px": [],
                "reason": "the vision service could not be reached",
            } for entry in request["locations"]]}

    async def _pictures(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Keep the picture each camera judged from, so the finding can be looked at."""
        pictures = []
        if self._save_picture is None:
            return pictures
        for camera in result.get("cameras") or []:
            if not camera.get("usable"):
                continue
            try:
                jpeg, _, _ = await vision_call(
                    self._client().request_raw,
                    f"/cameras/{camera['camera']}/frame?at={float(camera['captured_at']):.6f}&max_stale_ms=10000",
                    timeout=5.0)
                name = await asyncio.to_thread(self._save_picture,
                                               f"checks/{self._count:04d}-{camera['camera']}.jpg", jpeg)
            except Exception as exc:
                logger.debug("Could not keep the deck check picture from %s: %s", camera.get("camera"), exc)
                continue
            if name:
                pictures.append({"camera": camera["camera"], "file": name})
        return pictures

    async def before_run(self, executor: Any, node_id: Any = None) -> None:
        """The deck check before a run's first step. Returns to let the run start; raises to stop it."""
        policy = deck_policy(self._graph)
        if policy == "off":
            return
        while True:
            self._count += 1
            try:
                positions = executor._current_positions()
            except Exception:
                positions = None
            request = deck_check_request(self._bravo, positions)
            result = await self._ask(request)
            findings = list(result.get("findings") or [])
            decision = decide(policy, findings)
            pictures = await self._pictures(result)
            await executor._emit({
                "type": "workflow:check", "check": "deck", "policy": policy, "decision": decision,
                "summary": summarise(findings), "findings": findings, "pictures": pictures,
                "cameras": result.get("cameras") or [], "attempt": self._count,
            })
            if decision == "pass":
                return
            choices = ["retry", "abort"] if policy == "require" else ["continue", "retry", "abort"]
            answer = (await executor.request_hold({
                "check": "deck", "policy": policy, "node_id": node_id, "message": hold_message(policy, findings),
                "findings": findings, "pictures": pictures, "choices": choices,
            })).strip().lower()
            if answer == "retry":
                continue
            if answer == "continue" and policy != "require":
                await executor._emit({"type": "workflow:check_override", "check": "deck", "policy": policy,
                                      "summary": summarise(findings)})
                return
            # Anything else, including an answer this policy does not offer, stops the run.
            raise OperatorCancelled("The deck check was not accepted, so the run did not start.")
