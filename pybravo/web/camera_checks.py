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
import time
from collections.abc import Callable
from typing import Any

from pybravo.web import vision_scene
from pybravo.web.vision_routes import vision_call
from pybravo.workflow.executor import OperatorCancelled

logger = logging.getLogger(__name__)

POLICIES = ("off", "record", "advise", "require")
DEFAULT_POLICY = "advise"
DECK_POLICY_PROPERTY = "deck_check"
# Checks after individual steps. The Start node's setting applies to every
# step; a step's own setting overrides it for that step.
STEP_POLICY_PROPERTY = "step_checks"
NODE_POLICY_PROPERTY = "camera_check"

# After these steps tips should be on the head, or gone from it.
TIP_STEPS = {"tips/TipsOn": "present", "tips/TipsOff": "absent"}
# After these steps the deck has changed, so it is looked at again.
PLATE_STEPS = frozenset({"plate/PickPlace", "plate/Stack", "plate/Destack", "plate/Mount", "plate/Unmount",
                         "plate/Delid", "plate/Relid"})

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


def step_policy(graph_data: dict[str, Any], properties: dict[str, Any] | None) -> str:
    """The policy for a check after one step: the step's own, else the workflow's, else the default."""
    own = str((properties or {}).get(NODE_POLICY_PROPERTY) or "").strip().lower()
    if own in POLICIES:
        return own
    node = start_node(graph_data)
    shared = str(((node or {}).get("properties") or {}).get(STEP_POLICY_PROPERTY) or "").strip().lower()
    return shared if shared in POLICIES else DEFAULT_POLICY


# After these steps the tips are compared with each other. It is recorded and
# never holds the run, whatever the policy: a run held with liquid in the tips
# on the strength of an untried observation would do more harm than good.
LIQUID_STEPS = frozenset({"liquid/Aspirate", "liquid/Dispense", "liquid/Mix"})


def has_step_check(node_type: str) -> bool:
    return node_type in TIP_STEPS or node_type in PLATE_STEPS or node_type in LIQUID_STEPS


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
    if finding.get("check") == "tips_on_head":
        if finding.get("verdict") == "mismatch":
            return ("The camera does not see tips on the head." if finding.get("expected") == "present"
                    else "The camera still sees something under the head where the tips were.")
        if finding.get("verdict") == "unknown":
            return f"Tips on the head could not be checked ({finding.get('reason') or 'no reason given'})."
        return "Tips on the head: as expected."
    if finding.get("check") == "tips_uniformity":
        if finding.get("verdict") == "mismatch":
            return f"The tips do not all look alike: {finding.get('reason') or 'one column differs'}."
        if finding.get("verdict") == "unknown":
            return f"The tips could not be compared with each other ({finding.get('reason') or 'no reason given'})."
        return "Every column of tips looks like the others."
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


OBSERVATION_CAVEATS = [
    "The cameras see whether a deck position is occupied, never what is in it.",
    "A position marked unknown was not seen. It is not known to be empty.",
    "This is an aid to preparing a run. It does not replace looking at the deck, and it approves nothing.",
]


def deck_observation(result: dict[str, Any]) -> dict[str, Any]:
    """A deck check's result as a plain observation: per position, what the model says and what the cameras saw.

    For a planner deciding what still has to be asked of a person. ``agrees``
    is true or false when a camera could tell, and null when none could.
    """
    positions = []
    summary = {"agree": 0, "disagree": 0, "unknown": 0}
    for finding in result.get("findings") or []:
        seen = finding.get("verdict") in ("ok", "mismatch")
        agrees = (finding.get("verdict") == "ok") if seen else None
        summary["agree" if agrees else "disagree" if agrees is False else "unknown"] += 1
        positions.append({
            "location": finding.get("location"),
            "deck_model": finding.get("expected"),
            "deck_model_labware": finding.get("expected_label") or None,
            "camera": finding.get("observed") if seen else "unknown",
            "agrees": agrees,
            "confidence": finding.get("confidence") if seen else 0.0,
            "reason": finding.get("reason") or "",
        })
    cameras = [{"camera": camera.get("camera"), "took_part": bool(camera.get("usable")),
                "reason": camera.get("reason") or ""} for camera in result.get("cameras") or []]
    return {
        "source": "camera", "observed_at": result.get("checked_at"),
        "any_camera_took_part": any(camera["took_part"] for camera in cameras),
        "positions": sorted(positions, key=lambda item: item["location"] or 0),
        "summary": summary, "cameras": cameras, "caveats": list(OBSERVATION_CAVEATS),
    }


def _unknown(check: str, target: str, expected: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"check": check, "target": target, "camera": None, "cameras": [], "expected": expected,
            "expected_label": "", "observed": "unknown", "verdict": "unknown", "confidence": 0.0, "change": None,
            "region_px": [], "reason": reason, **extra}


def step_hold_message(policy: str, task_name: str, findings: list[dict[str, Any]]) -> str:
    step = task_name.rsplit("/", 1)[-1]
    lines = [f"After {step}, the camera's view is not what this step should leave."]
    lines += [describe(finding) for finding in findings if finding.get("verdict") == "mismatch"]
    unknowns = [describe(finding) for finding in findings if finding.get("verdict") == "unknown"]
    if policy == "require":
        lines += unknowns
        lines.append("This workflow requires this check to pass. Put it right and check again, or stop the run. "
                     "The step itself has already finished; checking again does not repeat it.")
    else:
        if unknowns:
            lines.append(f"{len(unknowns)} other thing(s) could not be checked.")
        lines.append("Look at the instrument itself before choosing. The camera can be wrong. "
                     "The step itself has already finished; checking again does not repeat it.")
    return "\n".join(lines)


class CameraCheckRunner:
    """Runs camera checks for one workflow run and applies the workflow's policy."""

    def __init__(self, *, graph_data: dict[str, Any], bravo: Any, client: Callable[[], Any],
                 save_picture: Callable[[str, bytes], str | None] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._graph = graph_data
        self._bravo = bravo
        self._client = client
        self._save_picture = save_picture
        self._clock = clock
        self._count = 0
        self._before: dict[Any, dict[str, Any]] = {}

    async def _ask(self, request: dict[str, Any], path: str = "/checks/deck") -> dict[str, Any]:
        """The vision service's findings, or all-unknown findings when it cannot be reached."""
        try:
            return await vision_call(self._client().request_json, path, method="POST",
                                     payload=request, timeout=15.0)
        except Exception as exc:
            logger.warning("A camera check could not reach the vision service: %s", exc)
            reason = "the vision service could not be reached"
            if path != "/checks/deck":
                return {"cameras": [], "error": str(exc), "findings": [
                    _unknown(request.get("check", "region"), request.get("target", "region"),
                             request.get("expected", "present"), reason)]}
            return {"cameras": [], "error": str(exc), "findings": [
                _unknown("deck_occupancy", f"deck/{entry['location']}",
                         "occupied" if entry["expected_occupied"] else "empty", reason,
                         location=entry["location"], expected_label=entry.get("label") or "")
                for entry in request["locations"]]}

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

    # -- checks after individual steps ---------------------------------------------

    def _positions(self, executor: Any) -> dict[str, float]:
        try:
            return dict(executor._current_positions() or {})
        except Exception:
            return {}

    async def before_node(self, executor: Any, node_id: Any, node_type: str, properties: dict[str, Any]) -> None:
        """Note the moment a step begins, so its result can be compared with how things looked before."""
        if not has_step_check(node_type) or step_policy(self._graph, properties) == "off":
            return
        try:
            head = vision_scene.head_parameters(self._bravo)
        except Exception:
            head = {}
        self._before[node_id] = {"time": self._clock(), "positions": self._positions(executor), "head": head}

    async def _step_result(self, executor: Any, node_type: str, before: dict[str, Any]) -> dict[str, Any]:
        """What the cameras make of the state a step should have left."""
        positions = self._positions(executor)
        if node_type in PLATE_STEPS:
            return await self._ask(deck_check_request(self._bravo, positions))
        try:
            head = vision_scene.head_parameters(self._bravo)
        except Exception:
            head = {}
        if node_type in LIQUID_STEPS:
            columns = vision_scene.tip_columns(positions, head, head.get("attached_tip_length_mm"))
            if not columns:
                return {"cameras": [], "findings": [_unknown(
                    "tips_uniformity", "head/tips", "uniform",
                    "there are no tips of known length on a head of known position to look at")]}
            request = {"check": "tips_uniformity", "target": "head/tips", "expected": "uniform", "columns": columns,
                       "exclude_boxes": [{"lower_mm": box["lower_mm"], "upper_mm": box["upper_mm"]}
                                         for box in vision_scene.head_boxes(positions, {**head, "tips_on": False})]}
            return await self._ask(request, "/checks/tip-columns")
        expected = TIP_STEPS[node_type]
        # Tips just picked up are measured by the tips now on the head; tips
        # just ejected by the ones that were on it before.
        length = (head if expected == "present" else before["head"]).get("attached_tip_length_mm")
        region = vision_scene.tips_box(positions, head, length)
        if region is None:
            why = ("the head has no known position" if not vision_scene.head_boxes(positions, head)
                   else "the tip length is not known, so there is nowhere to look")
            return {"cameras": [], "findings": [_unknown("tips_on_head", "head/tips", expected, why)]}
        earlier = [box for box in vision_scene.head_boxes(before["positions"], before["head"])]
        earlier_tips = vision_scene.tips_box(before["positions"], before["head"],
                                             before["head"].get("attached_tip_length_mm") or length)
        if earlier_tips is not None:
            earlier.append(earlier_tips)
        request = {
            "check": "tips_on_head", "target": "head/tips", "label": "tips", "expected": expected,
            "region": region, "reference_at": before["time"],
            "exclude_boxes": [{"lower_mm": box["lower_mm"], "upper_mm": box["upper_mm"]}
                              for box in vision_scene.head_boxes(positions, {**head, "tips_on": False})],
            "reference_exclude_boxes": [{"lower_mm": box["lower_mm"], "upper_mm": box["upper_mm"]} for box in earlier],
        }
        return await self._ask(request, "/checks/region")

    async def after_node(self, executor: Any, node_id: Any, node_type: str, properties: dict[str, Any],
                         result: Any = None) -> None:
        """Look at what a finished step left. Returns to let the run go on; raises to stop it."""
        before = self._before.pop(node_id, None)
        if before is None:
            return
        policy = step_policy(self._graph, properties)
        if node_type in LIQUID_STEPS:
            policy = "record"          # an observation only; see LIQUID_STEPS
        while True:
            self._count += 1
            try:
                outcome = await self._step_result(executor, node_type, before)
            except Exception as exc:
                # A fault in the check itself is "could not be checked", never a pass.
                logger.exception("The camera check after %s failed", node_type)
                outcome = {"cameras": [], "findings": [
                    _unknown("step", f"step/{node_id}", "", f"the check itself failed: {exc}")]}
            findings = list(outcome.get("findings") or [])
            decision = decide(policy, findings)
            pictures = await self._pictures(outcome)
            await executor._emit({
                "type": "workflow:check", "check": "step", "node_id": node_id, "task_name": node_type,
                "policy": policy, "decision": decision, "summary": summarise(findings), "findings": findings,
                "pictures": pictures, "cameras": outcome.get("cameras") or [], "attempt": self._count,
            })
            if decision == "pass":
                return
            choices = ["retry", "abort"] if policy == "require" else ["continue", "retry", "abort"]
            answer = (await executor.request_hold({
                "check": "step", "policy": policy, "node_id": node_id, "task_name": node_type,
                "message": step_hold_message(policy, node_type, findings), "findings": findings,
                "pictures": pictures, "choices": choices,
            })).strip().lower()
            if answer == "retry":
                continue
            if answer == "continue" and policy != "require":
                await executor._emit({"type": "workflow:check_override", "check": "step", "node_id": node_id,
                                      "policy": policy, "summary": summarise(findings)})
                return
            raise OperatorCancelled(f"The check after {node_type.rsplit('/', 1)[-1]} was not accepted, "
                                    "so the run stopped there.")
