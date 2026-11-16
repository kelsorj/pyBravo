"""A row of pipette tips drawn into a rendered picture, for tests.

The tips hang in one plane: parallel, evenly spaced, their ends on one line.
Each is drawn as the camera would see a clear plastic cone: a faint lightening
of whatever is behind it, with a wall down each side. Above them the head's
underside is drawn as a pale blur, as it is in a real picture, so the tips'
tops are lost in it and only their lower stretch shows.
"""

from __future__ import annotations

import cv2
import numpy as np

from pybravo.vision.pose import CameraModel


def tip_row(first, count=16, pitch_mm=4.5, along=(0.0, 1.0, 0.0), length_mm=18.0, top_mm=2.3, end_mm=0.7, lower=None,
            shoulder=None):
    """Where a row of tips is: ``first`` is the end of tip 0 in machine millimetres (Z up).

    ``lower`` maps a tip's index to how many millimetres lower than the rest
    it ends, as a tip not pushed fully on does. ``shoulder`` is a height and
    a width, both in millimetres, where the tip's taper changes: larger tips
    are a narrow nozzle below a wide body, not one cone.
    """
    return {"first": np.asarray(first, float), "count": count, "pitch_mm": pitch_mm,
            "along": np.asarray(along, float) / np.linalg.norm(along), "length_mm": length_mm,
            "top_mm": top_mm, "end_mm": end_mm, "lower": dict(lower or {}), "shoulder": shoulder}


def tip_point(row, index: float, height_mm: float, across_mm: float = 0.0) -> np.ndarray:
    """A point on tip ``index``: ``height_mm`` above its end, ``across_mm`` to the side along the row."""
    return row["first"] + (index * row["pitch_mm"] + across_mm) * row["along"] + np.array([0.0, 0.0, height_mm])


def draw_tips(picture: np.ndarray, camera: CameraModel, row, *, wall=70.0, body=0.3, seed=3) -> np.ndarray:
    """Draw the row of tips, and the blurred underside of the head they hang from, into a picture."""
    result = picture.astype(np.float32)
    height, width = picture.shape[:2]
    length = row["length_mm"]
    # A tip's outline: its width at each height from its end to its top.
    outline = [(0.0, row["end_mm"]), (length, row["top_mm"])]
    if row.get("shoulder"):
        outline.insert(1, (float(row["shoulder"][0]), float(row["shoulder"][1])))
    for index in range(row["count"]):
        end = -float(row.get("lower", {}).get(index, 0.0))
        heights = [end if at == 0.0 else at for at, _ in outline]
        left = [tip_point(row, index, at, -0.5 * wide) for at, (_, wide) in zip(heights, outline, strict=True)]
        right = [tip_point(row, index, at, 0.5 * wide) for at, (_, wide) in zip(heights, outline, strict=True)]
        left_wall, right_wall = camera.project(np.array(left)), camera.project(np.array(right))
        polygon = np.vstack([left_wall, right_wall[::-1]])
        if not np.isfinite(polygon).all():
            continue
        mask = np.zeros((height, width), np.float32)
        cv2.fillPoly(mask, [np.round(polygon * 8).astype(np.int32)], 1.0, lineType=cv2.LINE_AA, shift=3)
        # Clear plastic: what is behind shows through, washed towards a pale grey.
        result = result * (1.0 - body * mask[..., None]) + 205.0 * body * mask[..., None]
        walls = np.zeros((height, width), np.float32)
        for wall_line in (left_wall, right_wall):
            cv2.polylines(walls, [np.round(wall_line * 8).astype(np.int32)], False, 1.0, 1, cv2.LINE_AA, shift=3)
        walls = cv2.GaussianBlur(walls, (0, 0), 0.8)
        result += wall * walls[..., None] * np.where(result.mean(axis=2, keepdims=True) > 128, -1.0, 1.0)

    # The head: a pale slab above the tips, far out of focus.
    top_left, top_right = tip_point(row, -3.0, length), tip_point(row, row["count"] + 2.0, length)
    edge = camera.project(np.array([top_left, top_right]))
    if np.isfinite(edge).all():
        slab = np.zeros((height, width), np.float32)
        above = np.array([[0, 0], [width, 0], [width, max(0.0, edge[1][1])], [0, max(0.0, edge[0][1])]])
        cv2.fillPoly(slab, [np.round(above).astype(np.int32)], 1.0)
        slab = cv2.GaussianBlur(slab, (0, 0), max(4.0, width / 60.0))
        result = result * (1.0 - slab[..., None]) + 175.0 * slab[..., None]
    result = cv2.GaussianBlur(result, (0, 0), 0.7)
    result += np.random.default_rng(seed).normal(0.0, 2.5, result.shape)
    return np.clip(result, 0, 255).astype(np.uint8)
