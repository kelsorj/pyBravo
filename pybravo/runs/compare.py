"""Comparing a run with a reference run of the same workflow, picture by picture.

A run that went well can be kept as the reference for its workflow. Any later
run can then be laid beside it: the picture taken when step N started (or
ended) against the picture taken at the same point of the reference. Where the
two differ, something about that step was not the same: a plate missing, tips
not picked up, a lid left on. No detector has to know what to look for.

This is a way to look, not a judgement. Two pictures can differ for reasons
that do not matter (a hand in the background, a light switched on), and can
look the same when something that matters is too small to see.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

MAX_PAIRS = 400
BATCH = 20

PairKey = tuple[Any, str, int, str]


def snapshots(events: list[dict[str, Any]]) -> dict[PairKey, dict[str, Any]]:
    """A run's step pictures, keyed so the same point of another run of the workflow has the same key.

    The key is the step, whether it was starting or ending, which time round
    (a step in a loop runs more than once), and the camera.
    """
    found: dict[PairKey, dict[str, Any]] = {}
    seen: dict[tuple[Any, str, str], int] = {}
    for event in events:
        if event.get("type") != "workflow:evidence" or event.get("kind") != "snapshot":
            continue
        if event.get("phase") not in ("start", "end") or event.get("node_id") is None:
            continue
        base = (event["node_id"], str(event["phase"]), str(event.get("camera")))
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        found[(base[0], base[1], occurrence, base[2])] = event
    return found


def pair_runs(run_events: list[dict[str, Any]], reference_events: list[dict[str, Any]]) -> dict[str, Any]:
    """Which pictures of a run have a counterpart in the reference, and which have none."""
    ours, theirs = snapshots(run_events), snapshots(reference_events)
    pairs = []
    for key in ours:
        if key not in theirs:
            continue
        node_id, phase, occurrence, camera = key
        pairs.append({
            "id": f"{node_id}/{phase}/{occurrence}/{camera}", "node_id": node_id, "phase": phase,
            "occurrence": occurrence, "camera": camera, "task_name": ours[key].get("task_name") or "",
            "file": ours[key]["file"], "reference_file": theirs[key]["file"], "for_seq": ours[key].get("for_seq"),
        })
    return {
        "pairs": pairs,
        "only_in_run": len([key for key in ours if key not in theirs]),
        "only_in_reference": len([key for key in theirs if key not in ours]),
    }


async def compare_runs(run_dir: Path, reference_dir: Path, run_events: list[dict[str, Any]],
                       reference_events: list[dict[str, Any]],
                       compare: Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]],
                       read: Callable[[Path], Awaitable[bytes]]) -> dict[str, Any]:
    """Compare every paired picture. ``compare`` judges a batch of pairs; ``read`` loads a file."""
    paired = pair_runs(run_events, reference_events)
    pairs = paired["pairs"][:MAX_PAIRS]
    results: dict[str, dict[str, Any]] = {}
    for start in range(0, len(pairs), BATCH):
        batch = []
        for pair in pairs[start:start + BATCH]:
            try:
                current = await read(run_dir / pair["file"])
                reference = await read(reference_dir / pair["reference_file"])
            except OSError:
                results[pair["id"]] = {"verdict": "unknown", "reason": "a picture is missing", "changed": None,
                                       "cells": []}
                continue
            batch.append({"id": pair["id"], "current": base64.b64encode(current).decode("ascii"),
                          "reference": base64.b64encode(reference).decode("ascii")})
        if batch:
            for result in await compare(batch):
                results[str(result.get("id"))] = result
    summary = {"same": 0, "different": 0, "unclear": 0, "unknown": 0}
    compared = []
    for pair in pairs:
        result = results.get(pair["id"]) or {"verdict": "unknown", "reason": "it was not compared", "changed": None,
                                             "cells": []}
        verdict = result.get("verdict") if result.get("verdict") in summary else "unknown"
        summary[verdict] += 1
        compared.append({**pair, "verdict": verdict, "reason": result.get("reason") or "",
                         "changed": result.get("changed"), "cells": result.get("cells") or [],
                         "width": result.get("width"), "height": result.get("height")})
    return {
        "pictures": compared, "summary": summary,
        "only_in_run": paired["only_in_run"], "only_in_reference": paired["only_in_reference"],
        "truncated": len(paired["pairs"]) > MAX_PAIRS,
    }
