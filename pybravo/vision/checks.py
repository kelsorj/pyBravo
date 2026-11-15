"""Looking at a camera picture to see whether the deck is as the software expects.

The method is deliberately simple and says so when it cannot tell. Each deck
position has a region in the picture, found from the camera's solved position.
That region is compared with the same region in a reference picture of the
empty deck: much the same means empty, clearly different means something is
there. In between, or whenever the comparison cannot be trusted (too dark,
hidden, too small, no reference), the answer is ``unknown``, never a guess.

A check produces findings. It never decides what happens next: that is policy,
and it belongs to the caller.

Limits worth knowing:

- It detects that *something* is in a position, not what it is. A plate where a
  tip box should be passes. Height and labware class need a depth camera.
- A position hidden behind a nearer one, as a low side camera sees the back
  rows, is reported as unknown, not as empty.
- Thresholds were set on synthetic pictures. On real pictures expect to tune
  them; until then treat a finding as a prompt to look, not as a fact.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from pybravo.vision import projection

# Below this much change a region looks like its reference; above the second,
# it clearly does not. Between the two the check will not say.
SAME_BELOW = 0.22
DIFFERENT_ABOVE = 0.45

MIN_REGION_PIXELS = 200
MIN_VISIBLE_FRACTION = 0.5
MIN_UNHIDDEN_FRACTION = 0.4
TOO_DARK = 14.0
TOO_BRIGHT = 247.0


@dataclass
class RegionComparison:
    """How a region of the current picture differs from the same region of a reference."""

    change: float | None        # 0 the same, 1 entirely different; None when it cannot be judged
    reason: str
    pixels: int = 0
    brightness: float = 0.0


def decode(jpeg: bytes) -> np.ndarray | None:
    """A BGR picture from JPEG bytes, or None if they are not a picture."""
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    return image if image is not None and image.size else None


def polygon_mask(shape: tuple[int, int], polygon: Any) -> np.ndarray:
    mask = np.zeros(shape, np.uint8)
    points = np.round(np.asarray(polygon, dtype=float)).astype(np.int32)
    if len(points) >= 3:
        cv2.fillPoly(mask, [points], 255)
    return mask


def _grey(image: np.ndarray) -> np.ndarray:
    grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY).astype(np.float32)
    # A little blur makes the comparison tolerant of sensor noise and of a
    # camera that has moved by a pixel or two.
    return cv2.GaussianBlur(grey, (0, 0), 2.0)


def compare_region(reference: np.ndarray, current: np.ndarray, mask: np.ndarray) -> RegionComparison:
    """Compare the masked region of two pictures from the same fixed camera."""
    if reference.shape != current.shape:
        return RegionComparison(None, "the picture is a different size from the reference")
    selected = mask > 0
    pixels = int(selected.sum())
    if pixels < MIN_REGION_PIXELS:
        return RegionComparison(None, "too little of it shows in the picture", pixels)
    reference_grey, current_grey = _grey(reference), _grey(current)
    brightness = float(current_grey[selected].mean())
    if brightness < TOO_DARK:
        return RegionComparison(None, "the picture is too dark there", pixels, brightness)
    if brightness > TOO_BRIGHT:
        return RegionComparison(None, "the picture is washed out there", pixels, brightness)

    # Lighting that changed everywhere is not a change on the deck: scale the
    # current picture so its overall level matches the reference.
    scale = float(np.median(reference_grey)) / max(float(np.median(current_grey)), 1.0)
    levelled = current_grey * min(max(scale, 0.33), 3.0)

    a = reference_grey[selected]
    b = levelled[selected]
    level = min(1.0, float(np.abs(a - b).mean()) / 42.0)

    structure = 0.0
    if a.std() > 3.0 or b.std() > 3.0:
        # Does the pattern of light and dark in the region still match?
        correlation = float(np.mean((a - a.mean()) * (b - b.mean())) / max(float(a.std() * b.std()), 1e-6))
        structure = 1.0 - max(0.0, min(1.0, correlation))
        # A region that was plain and now has structure (or the reverse) has changed.
        if min(a.std(), b.std()) <= 3.0:
            structure = max(structure, 0.6)
    return RegionComparison(max(level, structure * 0.9), "", pixels, brightness)


def _confidence(change: float) -> float:
    """How far a change sits from the undecided band, 0.5 to 1."""
    if change <= SAME_BELOW:
        return 0.5 + 0.5 * (SAME_BELOW - change) / SAME_BELOW
    if change >= DIFFERENT_ABOVE:
        return 0.5 + 0.5 * min(1.0, (change - DIFFERENT_ABOVE) / (1.0 - DIFFERENT_ABOVE))
    return 0.0


def check_deck(*, camera: str, matrix: Any, reference: np.ndarray, current: np.ndarray,
               locations: list[dict[str, Any]], exclude_boxes: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """One finding per deck position this camera was asked about.

    Each entry of ``locations`` gives ``location``, ``expected_occupied`` and
    ``region`` (``lower_mm`` / ``upper_mm``: the space labware would fill).
    ``exclude_boxes`` are things known to be in view that are not on the deck,
    such as the head.
    """
    height, width = current.shape[:2]
    projected = []
    for entry in locations:
        region = entry.get("region") or {}
        shape = projection.project_box(matrix, region.get("lower_mm", (0, 0, 0)), region.get("upper_mm", (0, 0, 0))) \
            if region else None
        projected.append((entry, shape))
    excluded = np.zeros((height, width), np.uint8)
    for item in exclude_boxes or []:
        shape = projection.project_box(matrix, item["lower_mm"], item["upper_mm"])
        if shape is not None:
            excluded |= polygon_mask((height, width), shape["outline"])

    findings = []
    for entry, shape in projected:
        expected = "occupied" if entry.get("expected_occupied") else "empty"
        finding = {
            "check": "deck_occupancy", "target": f"deck/{entry.get('location')}", "location": entry.get("location"),
            "camera": camera, "expected": expected, "expected_label": entry.get("label") or "",
            "observed": "unknown", "verdict": "unknown", "confidence": 0.0, "reason": "", "change": None,
            "region_px": [],
        }
        findings.append(finding)
        if shape is None:
            finding["reason"] = "the position is behind the camera"
            continue
        outline = shape["outline"]
        finding["region_px"] = [[round(x, 1), round(y, 1)] for x, y in outline]
        if projection.visible_fraction(outline, width, height) < MIN_VISIBLE_FRACTION:
            finding["reason"] = "most of the position is outside the picture"
            continue
        mask = polygon_mask((height, width), outline)
        whole = int((mask > 0).sum())
        # Anything nearer the camera may hide this position: the head, and the
        # space above every nearer position, whatever is or is not in it.
        nearer = excluded.copy()
        blockers = []
        for other, other_shape in projected:
            if other is entry or other_shape is None or other_shape["depth"] >= shape["depth"]:
                continue
            other_mask = polygon_mask((height, width), other_shape["outline"])
            if (other_mask & mask).any():
                nearer |= other_mask
                blockers.append(other.get("location"))
        mask[nearer > 0] = 0
        left = int((mask > 0).sum())
        if whole == 0 or left / whole < MIN_UNHIDDEN_FRACTION:
            hidden_by_head = whole and int(((excluded > 0) & (polygon_mask((height, width), outline) > 0)).sum()) / whole > 0.3
            finding["reason"] = ("the head is in the way" if hidden_by_head
                                 else f"hidden behind position {min(blockers)}" if blockers else "hidden from this camera")
            continue
        comparison = compare_region(reference, current, mask)
        if comparison.change is None:
            finding["reason"] = comparison.reason
            continue
        finding["change"] = round(comparison.change, 3)
        finding["confidence"] = round(_confidence(comparison.change), 3)
        if comparison.change <= SAME_BELOW:
            finding["observed"] = "empty"
        elif comparison.change >= DIFFERENT_ABOVE:
            finding["observed"] = "occupied"
        else:
            finding["reason"] = "the picture differs from the empty deck, but not clearly"
            continue
        finding["verdict"] = "ok" if finding["observed"] == expected else "mismatch"
        if finding["verdict"] == "mismatch":
            finding["reason"] = ("something is there, and the deck model says it is empty" if expected == "empty"
                                 else "it looks empty, and the deck model says something is there")
    return findings


def check_region(*, camera: str, matrix: Any, reference: np.ndarray, current: np.ndarray, region: dict[str, Any],
                 expected: str, check: str, target: str, label: str = "",
                 exclude_boxes: list[dict[str, Any]] | None = None,
                 reference_exclude_boxes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Whether something is now in a region of space that was clear in an earlier picture.

    ``reference`` is a picture from the same camera taken when the region was
    known to be clear, such as just before the step that should have put
    something there. ``expected`` is ``present`` or ``absent``. The answer is
    ``unknown`` whenever the two pictures cannot fairly be compared: the region
    is out of view, or something else (``exclude_boxes`` now,
    ``reference_exclude_boxes`` then) covers too much of it.
    """
    finding = {
        "check": check, "target": target, "camera": camera, "expected": expected, "expected_label": label,
        "observed": "unknown", "verdict": "unknown", "confidence": 0.0, "reason": "", "change": None, "region_px": [],
    }
    height, width = current.shape[:2]
    shape = projection.project_box(matrix, region["lower_mm"], region["upper_mm"])
    if shape is None:
        finding["reason"] = "it is behind the camera"
        return finding
    outline = shape["outline"]
    finding["region_px"] = [[round(x, 1), round(y, 1)] for x, y in outline]
    if projection.visible_fraction(outline, width, height) < MIN_VISIBLE_FRACTION:
        finding["reason"] = "most of it is outside the picture"
        return finding
    mask = polygon_mask((height, width), outline)
    whole = int((mask > 0).sum())
    for boxes, why in ((reference_exclude_boxes, "the head was already there in the earlier picture"),
                       (exclude_boxes, "something is in the way")):
        covered = np.zeros((height, width), np.uint8)
        for item in boxes or []:
            other = projection.project_box(matrix, item["lower_mm"], item["upper_mm"])
            if other is not None:
                covered |= polygon_mask((height, width), other["outline"])
        mask[covered > 0] = 0
        if whole == 0 or int((mask > 0).sum()) / whole < MIN_UNHIDDEN_FRACTION:
            finding["reason"] = why
            return finding
    comparison = compare_region(reference, current, mask)
    if comparison.change is None:
        finding["reason"] = comparison.reason
        return finding
    finding["change"] = round(comparison.change, 3)
    finding["confidence"] = round(_confidence(comparison.change), 3)
    if comparison.change <= SAME_BELOW:
        finding["observed"] = "absent"
    elif comparison.change >= DIFFERENT_ABOVE:
        finding["observed"] = "present"
    else:
        finding["reason"] = "the picture changed there, but not clearly"
        return finding
    finding["verdict"] = "ok" if finding["observed"] == expected else "mismatch"
    return finding


# -- tips compared with each other ----------------------------------------------

PROFILE_BINS = 24
MIN_COLUMNS = 4
# A column whose light-and-dark pattern is this many grey levels from its
# neighbours' is the odd one out.
ODD_ONE_OUT_LEVELS = 14.0


def _column_profile(grey: np.ndarray, mask: np.ndarray) -> np.ndarray | None:
    """How brightness runs from the top of a column of tips to the bottom, in a fixed number of steps."""
    rows = np.where(mask.any(axis=1))[0]
    if len(rows) < PROFILE_BINS or int((mask > 0).sum()) < MIN_REGION_PIXELS // 2:
        return None
    selected = mask > 0
    means = np.array([grey[row][selected[row]].mean() if selected[row].any() else np.nan
                      for row in range(rows[0], rows[-1] + 1)])
    means = means[~np.isnan(means)]
    if len(means) < PROFILE_BINS:
        return None
    edges = np.linspace(0, len(means), PROFILE_BINS + 1).astype(int)
    return np.array([means[edges[index]:max(edges[index + 1], edges[index] + 1)].mean() for index in range(PROFILE_BINS)])


def check_tip_columns(*, camera: str, matrix: Any, current: np.ndarray, columns: list[dict[str, Any]],
                      exclude_boxes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Whether every column of tips looks like its neighbours.

    After an aspirate every tip should hold the same amount, so every column
    of tips should look alike from the side. A column that does not is worth
    a look: a tip that drew air, a clog, a tip that is missing. This compares
    the tips with each other, so it needs no reference picture and no idea of
    what a full tip looks like.

    It is an observation, not a measurement of volume. It cannot see a fault
    that affects every column the same way, it needs the liquid to show
    against what is behind the tips, and it sees columns, not single tips:
    from the side the tips of one column hide each other. Seen at an angle a
    column's neighbour shows beside it, so the column next to the odd one may
    be named too.
    """
    finding: dict[str, Any] = {
        "check": "tips_uniformity", "target": "head/tips", "camera": camera, "expected": "uniform",
        "expected_label": "tips", "observed": "unknown", "verdict": "unknown", "confidence": 0.0, "reason": "",
        "change": None, "region_px": [], "odd_columns": [], "columns_seen": 0,
    }
    height, width = current.shape[:2]
    excluded = np.zeros((height, width), np.uint8)
    for item in exclude_boxes or []:
        shape = projection.project_box(matrix, item["lower_mm"], item["upper_mm"])
        if shape is not None:
            excluded |= polygon_mask((height, width), shape["outline"])
    grey = _grey(current)
    profiles: dict[int, np.ndarray] = {}
    outlines = []
    for column in columns:
        shape = projection.project_box(matrix, column["lower_mm"], column["upper_mm"])
        if shape is None or projection.visible_fraction(shape["outline"], width, height) < 0.9:
            continue
        mask = polygon_mask((height, width), shape["outline"])
        mask[excluded > 0] = 0
        profile = _column_profile(grey, mask)
        if profile is not None:
            profiles[int(column["index"])] = profile
            outlines.append(shape["outline"])
    finding["columns_seen"] = len(profiles)
    if len(profiles) < MIN_COLUMNS:
        finding["reason"] = "too few columns of tips can be seen to compare them with each other"
        return finding
    brightness = float(np.mean([profile.mean() for profile in profiles.values()]))
    if brightness < TOO_DARK:
        finding["reason"] = "the picture is too dark there"
        return finding
    hull = projection.convex_hull([point for outline in outlines for point in outline])
    finding["region_px"] = [[round(x, 1), round(y, 1)] for x, y in hull]
    indexes = sorted(profiles)
    distances = {}
    for index in indexes:
        # Compared with its six nearest columns: near enough that a slow change
        # of light across the head is not mistaken for an odd tip, and enough
        # of them that one odd neighbour does not make a good column look odd.
        near = sorted((other for other in indexes if other != index), key=lambda other: abs(other - index))[:6]
        typical = np.median(np.stack([profiles[other] for other in near]), axis=0)
        distances[index] = float(np.abs(profiles[index] - typical).mean())
    odd = [index for index in indexes if distances[index] >= ODD_ONE_OUT_LEVELS]
    worst = max(distances.values())
    finding["change"] = round(min(1.0, worst / (2 * ODD_ONE_OUT_LEVELS)), 3)
    finding["odd_columns"] = odd
    if odd:
        finding.update(observed="odd_one_out", verdict="mismatch",
                       confidence=round(min(1.0, 0.5 + 0.5 * (worst - ODD_ONE_OUT_LEVELS) / ODD_ONE_OUT_LEVELS), 3),
                       reason="column " + ", ".join(str(index + 1) for index in odd)
                              + (" does" if len(odd) == 1 else " do") + " not look like the columns beside it")
    elif worst <= ODD_ONE_OUT_LEVELS * 0.8:
        # The outermost columns are seen at an angle and always differ a little
        # from their neighbours, which is why this band is not narrower.
        finding.update(observed="uniform", verdict="ok",
                       confidence=round(1.0 - worst / ODD_ONE_OUT_LEVELS, 3))
    else:
        finding["reason"] = "one column differs a little from the columns beside it, but not clearly"
    return finding


# -- one whole picture against another ------------------------------------------

GRID_COLUMNS = 16
GRID_ROWS = 12
# One plate fills about six cells of this grid from a camera that sees the
# whole deck. Three or more clearly changed cells is "different"; none or one
# is "same" (a single cell flickers at a hard edge); two is left unclear.
PICTURE_DIFFERENT_CELLS = 3
PICTURE_SAME_CELLS = 1
# A fixed camera still moves a little: a knock, vibration from the instrument.
# Up to this many pixels of shift is taken out before comparing. More than
# that means the camera has moved and its pictures no longer line up.
MAX_SHAKE_PX = 8.0


def shake_between(reference: np.ndarray, current: np.ndarray) -> tuple[float, float, float]:
    """How far the current picture is shifted against the reference, and how sure that is.

    Returns (dx, dy, confidence) in pixels, by phase correlation of the two
    whole pictures. Confidence is low when the scenes differ too much to line up.
    """
    a = cv2.cvtColor(reference, cv2.COLOR_BGR2GRAY).astype(np.float32)
    b = cv2.cvtColor(current, cv2.COLOR_BGR2GRAY).astype(np.float32)
    window = cv2.createHanningWindow((a.shape[1], a.shape[0]), cv2.CV_32F)
    (dx, dy), confidence = cv2.phaseCorrelate(a, b, window)
    return float(dx), float(dy), float(confidence)


CAMERA_MOVED = "the camera has moved since the earlier picture, so the two no longer line up"


def steady(reference: np.ndarray, current: np.ndarray) -> tuple[np.ndarray, tuple[float, float] | None, str]:
    """The current picture with any small shake against the reference taken out.

    Returns the picture, the shift removed, and a problem. The problem is
    ``CAMERA_MOVED`` when the two pictures line up only with a shift too large
    to be shake: a camera that has been knocked makes every comparison with
    its older pictures meaningless. When the pictures cannot be lined up with
    confidence (the scenes differ too much), the picture is returned untouched
    with no shift and no problem.
    """
    if reference.shape != current.shape:
        return current, None, ""
    dx, dy, confidence = shake_between(reference, current)
    if confidence < 0.15:
        return current, None, ""
    if math.hypot(dx, dy) > MAX_SHAKE_PX:
        return current, None, CAMERA_MOVED
    if math.hypot(dx, dy) < 0.3:
        return current, (0.0, 0.0), ""
    move = np.float32([[1, 0, -dx], [0, 1, -dy]])
    aligned = cv2.warpAffine(current, move, (current.shape[1], current.shape[0]), flags=cv2.INTER_LINEAR,
                             borderMode=cv2.BORDER_REPLICATE)
    return aligned, (dx, dy), ""


def compare_pictures(reference: np.ndarray, current: np.ndarray) -> dict[str, Any]:
    """Where two pictures from the same fixed camera differ, cell by cell.

    The picture is cut into a grid and each cell compared as a region is in a
    deck check, so a change of lighting everywhere is not a difference and a
    change in one place is found and located. Returns the share of cells that
    clearly changed, the cells themselves, and a verdict: ``same``,
    ``different`` or ``unclear``. Pictures of different sizes, or too dark to
    judge, are ``unknown``.
    """
    if reference.shape != current.shape:
        return {"verdict": "unknown", "reason": "the pictures are different sizes", "changed": None, "cells": []}
    height, width = current.shape[:2]
    current, shake, problem = steady(reference, current)
    if problem:
        return {"verdict": "unknown", "reason": problem, "changed": None, "cells": []}
    cells = []
    judged = 0
    changed = 0
    for row in range(GRID_ROWS):
        for column in range(GRID_COLUMNS):
            x0, x1 = width * column // GRID_COLUMNS, width * (column + 1) // GRID_COLUMNS
            y0, y1 = height * row // GRID_ROWS, height * (row + 1) // GRID_ROWS
            mask = np.zeros((height, width), np.uint8)
            mask[y0:y1, x0:x1] = 255
            comparison = compare_region(reference, current, mask)
            if comparison.change is None:
                continue
            judged += 1
            if comparison.change >= DIFFERENT_ABOVE:
                changed += 1
                cells.append({"row": row, "column": column, "change": round(comparison.change, 3),
                              "box": [x0, y0, x1, y1]})
    if judged < GRID_ROWS * GRID_COLUMNS // 2:
        return {"verdict": "unknown", "reason": "too much of the picture is too dark or washed out to compare",
                "changed": None, "cells": []}
    verdict = ("different" if changed >= PICTURE_DIFFERENT_CELLS else "same" if changed <= PICTURE_SAME_CELLS
               else "unclear")
    return {"verdict": verdict, "reason": "", "changed": round(changed / judged, 4), "changed_cells": changed,
            "cells": cells, "grid": [GRID_COLUMNS, GRID_ROWS], "width": width, "height": height,
            "shake_px": [round(shake[0], 2), round(shake[1], 2)] if shake else None}


def combine_findings(per_camera: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """One finding per target from several cameras' findings.

    A camera that could tell outranks one that could not. Cameras that could
    tell and disagree cancel out: the answer is unknown.
    """
    by_target: dict[str, list[dict[str, Any]]] = {}
    for findings in per_camera:
        for finding in findings:
            by_target.setdefault(finding["target"], []).append(finding)
    combined = []
    for target in sorted(by_target, key=lambda name: (len(name), name)):
        group = by_target[target]
        decided = [finding for finding in group if finding["verdict"] != "unknown"]
        if not decided:
            best = dict(group[0])
            best["reason"] = "; ".join(f"{finding['camera']}: {finding['reason']}" for finding in group if finding["reason"])
        elif len({finding["observed"] for finding in decided}) > 1:
            best = dict(max(decided, key=lambda finding: finding["confidence"]))
            best.update(observed="unknown", verdict="unknown", confidence=0.0,
                        reason="cameras disagree: " + ", ".join(f"{f['camera']} sees it {f['observed']}" for f in decided))
        else:
            best = dict(max(decided, key=lambda finding: finding["confidence"]))
        best["cameras"] = [finding["camera"] for finding in group]
        combined.append(best)
    return combined
