"""What the software believes is on the deck, as boxes a camera view can be compared with.

The collision scene (``pybravo/physics/scene.py``) is the authority on where
pads and labware are. This module restates the same geometry with no physics
engine and no image library, so the server can hand it to a page or to a
camera check at any time. It never talks to the instrument: everything comes
from the profile's teachpoints and the deck model.

Coordinates are machine millimetres with Z up: X and Y as the instrument
reports them, Z = -(reported Z). A teachpoint is the A1 well of the labware
taught there, so a pad's corner is a fixed offset from it.
"""

from __future__ import annotations

import math
from typing import Any

from pybravo.deck.geometry import well_geometry_from_metadata
from pybravo.types import Axis

FRAME = "machine_xyz_z_up_mm"

# The plate pad's footprint and thickness relative to its teachpoint. These
# are the collision scene's numbers; tests/test_vision_scene.py fails if the
# two drift apart.
PAD_LOWER_OFFSET_MM = (-17.12, -13.97, -35.08)
PAD_UPPER_OFFSET_MM = (116.10, 76.96, 0.0)

# How much of the head above the barrels is drawn. An outline, not a model.
HEAD_BODY_HEIGHT_MM = 120.0
HEAD_MARGIN_MM = 10.0

_CORNER_NAMES = ("back-left", "back-right", "front-right", "front-left")


def _teachpoint(bravo: Any, location: int) -> tuple[float, float, float] | None:
    try:
        values = tuple(float(bravo._teachpoints.get_teachpoint(location, axis)) for axis in (Axis.X, Axis.Y, Axis.Z))
    except (KeyError, ValueError, TypeError):
        return None
    return values if all(math.isfinite(value) for value in values) else None


def _labware_box(item: Any, tx: float, ty: float, support: float) -> tuple[list[float], list[float]] | None:
    """A labware item's box, placed as the collision scene places it. None if its size is unknown."""
    metadata = getattr(item, "metadata", None) or {}
    try:
        dims = (float(item.length), float(item.width), float(item.height))
    except (AttributeError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in dims):
        return None
    try:
        offset_x = float(metadata.get("offset_x_mm") or 0)
        offset_y = float(metadata.get("offset_y_mm") or 0)
        wells = well_geometry_from_metadata(metadata)
        if wells.rows > 0 and wells.cols > 0:
            offset_x += (dims[0] - (wells.cols - 1) * wells.pitch_x_mm) / 2
            offset_y += (dims[1] - (wells.rows - 1) * wells.pitch_y_mm) / 2
    except (TypeError, ValueError, OverflowError):
        return None
    lower = [tx - offset_x, ty - offset_y, support]
    return lower, [lower[0] + dims[0], lower[1] + dims[1], lower[2] + dims[2]]


def head_parameters(bravo: Any) -> dict[str, Any]:
    """What a page needs to outline the head from live axis positions."""
    try:
        mode = bravo.head_mode.to_dict()
        rows, cols = int(mode.get("row_count") or 8), int(mode.get("column_count") or 12)
    except Exception:
        rows, cols = 8, 12
    head = bravo.profile.head
    teach_length = getattr(head, "teach_tip_length_mm", None)
    attached = getattr(bravo, "_attached_tip_length_mm", None)
    return {
        "rows": rows, "cols": cols,
        "pitch_mm": 9.0 * 8.0 / rows if rows else 9.0,
        "teach_tip_length_mm": float(teach_length) if teach_length else None,
        "tips_on": bool(getattr(bravo, "_tips_on_head", False)),
        "attached_tip_length_mm": float(attached) if attached else None,
    }


def head_boxes(positions: dict[str, float], head: dict[str, Any]) -> list[dict[str, Any]]:
    """The head, and any tips on it, as boxes at the given axis positions.

    Reported Z is referenced to the teach tip: with that tip on, its end is
    at ``-Z``. So the barrels end one teach-tip length above that, and
    whatever tips are on hang down from the barrels by their own length.
    Without a teach-tip length the head cannot be placed, and nothing is
    returned.
    """
    teach_length = head.get("teach_tip_length_mm")
    try:
        x, y, z = float(positions["X"]), float(positions["Y"]), float(positions["Z"])
    except (KeyError, TypeError, ValueError):
        return []
    if not teach_length or not all(math.isfinite(value) for value in (x, y, z)):
        return []
    pitch = float(head.get("pitch_mm") or 9.0)
    span_x = (int(head.get("cols") or 12) - 1) * pitch
    span_y = (int(head.get("rows") or 8) - 1) * pitch
    barrel_z = -z + float(teach_length)
    boxes = [{
        "id": "head/body", "kind": "head", "label": "Head",
        "lower_mm": [x - HEAD_MARGIN_MM, y - HEAD_MARGIN_MM, barrel_z],
        "upper_mm": [x + span_x + HEAD_MARGIN_MM, y + span_y + HEAD_MARGIN_MM, barrel_z + HEAD_BODY_HEIGHT_MM],
    }]
    tip_length = head.get("attached_tip_length_mm")
    if head.get("tips_on") and tip_length:
        boxes.append({
            "id": "head/tips", "kind": "tips", "label": "Tips",
            "lower_mm": [x - pitch / 2, y - pitch / 2, barrel_z - float(tip_length)],
            "upper_mm": [x + span_x + pitch / 2, y + span_y + pitch / 2, barrel_z],
        })
    return boxes


def tips_box(positions: dict[str, float], head: dict[str, Any], tip_length_mm: float | None) -> dict[str, Any] | None:
    """The space tips of a given length occupy under the barrels, whether or not tips are there.

    This is where to look to see whether tips are on the head. None when the
    head cannot be placed or the tip length is not known.
    """
    body = head_boxes(positions, {**head, "tips_on": False})
    if not body or not tip_length_mm or float(tip_length_mm) <= 0:
        return None
    pitch = float(head.get("pitch_mm") or 9.0)
    span_x = (int(head.get("cols") or 12) - 1) * pitch
    span_y = (int(head.get("rows") or 8) - 1) * pitch
    x, y = float(positions["X"]), float(positions["Y"])
    barrel_z = body[0]["lower_mm"][2]
    return {"lower_mm": [x - pitch / 2, y - pitch / 2, barrel_z - float(tip_length_mm)],
            "upper_mm": [x + span_x + pitch / 2, y + span_y + pitch / 2, barrel_z]}


def tip_columns(positions: dict[str, float], head: dict[str, Any], tip_length_mm: float | None) -> list[dict[str, Any]]:
    """The space under the barrels, cut into one box per column of tips.

    Columns run along X, so from a camera in front of the instrument they
    stand side by side. Empty when the head or the tips cannot be placed.
    """
    region = tips_box(positions, head, tip_length_mm)
    if region is None:
        return []
    pitch = float(head.get("pitch_mm") or 9.0)
    x = float(positions["X"])
    return [{"index": column,
             "lower_mm": [x + (column - 0.5) * pitch, region["lower_mm"][1], region["lower_mm"][2]],
             "upper_mm": [x + (column + 0.5) * pitch, region["upper_mm"][1], region["upper_mm"][2]]}
            for column in range(int(head.get("cols") or 12))]


def expected_scene(bravo: Any) -> dict[str, Any]:
    """Pads and labware as the software believes them to be, plus named points for calibration."""
    boxes: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []
    for location in range(1, 10):
        taught = _teachpoint(bravo, location)
        if taught is None:
            continue
        tx, ty, tz = taught
        lower = [tx + PAD_LOWER_OFFSET_MM[0], ty + PAD_LOWER_OFFSET_MM[1], -tz + PAD_LOWER_OFFSET_MM[2]]
        upper = [tx + PAD_UPPER_OFFSET_MM[0], ty + PAD_UPPER_OFFSET_MM[1], -tz + PAD_UPPER_OFFSET_MM[2]]
        boxes.append({"id": f"deck/{location}", "kind": "pad", "location": location,
                      "label": f"Position {location}", "lower_mm": lower, "upper_mm": upper})
        corners = ((lower[0], lower[1]), (upper[0], lower[1]), (upper[0], upper[1]), (lower[0], upper[1]))
        for name, (px, py) in zip(_CORNER_NAMES, corners, strict=True):
            points.append({"id": f"deck/{location}/{name}", "location": location,
                           "label": f"Position {location} pad, top {name} corner", "world": [px, py, upper[2]]})
        try:
            items = list(bravo._deck.get_stack(location).items)
        except Exception:
            items = []
        support = -tz
        for index, item in enumerate(items):
            box = _labware_box(item, tx, ty, support)
            if box is None:
                # Its size is not known, so nothing above it can be placed either.
                break
            boxes.append({
                "id": f"labware/{location}/{index}", "kind": "labware", "location": location,
                "label": str(getattr(item, "name", "") or "Labware"), "stack_index": index,
                "top": index == len(items) - 1, "lidded": bool(getattr(item, "is_lidded", False)),
                "labware_id": getattr(item, "id", None), "lower_mm": box[0], "upper_mm": box[1],
            })
            try:
                support += float(getattr(item, "stack_height", 0) or item.height)
            except (TypeError, ValueError):
                break
    return {"frame": FRAME, "boxes": boxes, "points": points, "head": head_parameters(bravo)}
