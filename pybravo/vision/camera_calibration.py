"""Where each camera's solved position is kept.

One untracked file holds every camera's calibration:
``config/camera_calibration.local.yaml``, or ``PYBRAVO_CAMERA_CALIBRATION_FILE``.
It is specific to how the cameras are mounted in one lab and is never
committed. Moving or refocusing a camera makes its entry wrong; solve again.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from pybravo.vision.pose import MAX_USABLE_RMS_PX, PoseError, PoseSolution, solve_camera

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
# A full set of deck cards is 9 cards of 7 markers of 4 corners, and a few hand-marked points besides.
MAX_POINTS = 400


def calibration_file() -> Path:
    configured = os.environ.get("PYBRAVO_CAMERA_CALIBRATION_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "config" / "camera_calibration.local.yaml"


def parse_points(points: Any) -> tuple[list[str], list[list[float]], list[list[float]]]:
    """Labels, machine positions and pixel positions from a list of point entries."""
    if not isinstance(points, list) or not points:
        raise PoseError("No points were given")
    if len(points) > MAX_POINTS:
        raise PoseError(f"At most {MAX_POINTS} points can be used")
    labels: list[str] = []
    world: list[list[float]] = []
    pixels: list[list[float]] = []
    for index, point in enumerate(points):
        try:
            position = [float(value) for value in point["world"]]
            pixel = [float(value) for value in point["pixel"]]
        except (KeyError, TypeError, ValueError):
            raise PoseError(f"Point {index + 1} needs a machine position and a pixel position") from None
        if len(position) != 3 or len(pixel) != 2:
            raise PoseError(f"Point {index + 1} needs three machine coordinates and two pixel coordinates")
        labels.append(str(point.get("label") or f"Point {index + 1}")[:120])
        world.append(position)
        pixels.append(pixel)
    return labels, world, pixels


def solve_from_request(request: dict[str, Any]) -> tuple[PoseSolution, list[dict[str, Any]]]:
    """Solve a camera from a request body; returns the solution and the points as stored."""
    labels, world, pixels = parse_points(request.get("points"))
    try:
        width, height = int(request.get("width") or 0), int(request.get("height") or 0)
    except (TypeError, ValueError):
        raise PoseError("The picture size is not known") from None
    hint = request.get("focal_hint_px")
    solution = solve_camera(world, pixels, width, height, float(hint) if hint else None)
    stored = [
        {"label": label, "world": position, "pixel": pixel, "error_px": round(error, 2)}
        for label, position, pixel, error in zip(labels, world, pixels, solution.residuals_px, strict=True)
    ]
    return solution, stored


def calibration_record(solution: PoseSolution, points: list[dict[str, Any]]) -> dict[str, Any]:
    """What is written to the file for one camera."""
    return {
        "model": solution.model.to_dict(),
        "rms_px": round(solution.rms_px, 3), "max_px": round(solution.max_px, 3),
        "quality": solution.quality, "warnings": list(solution.warnings),
        "points": points, "saved_at": time.time(),
    }


def load_all() -> dict[str, dict[str, Any]]:
    path = calibration_file()
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Camera calibration file %s could not be read: %s", path, exc)
        return {}
    cameras = data.get("cameras") if isinstance(data, dict) else None
    return {str(key): value for key, value in (cameras or {}).items() if isinstance(value, dict)}


def load(camera_id: str) -> dict[str, Any] | None:
    return load_all().get(camera_id)


def save(camera_id: str, solution: PoseSolution, points: list[dict[str, Any]]) -> dict[str, Any]:
    """Store a camera's calibration. A fit too poor to be one is refused."""
    if solution.rms_px > MAX_USABLE_RMS_PX:
        raise PoseError(f"This fit is {solution.rms_px:.1f} pixels out on average, too poor to save. "
                        "Check the point with the largest error and solve again.")
    record = calibration_record(solution, points)
    with _LOCK:
        cameras = load_all()
        cameras[camera_id] = record
        _write(cameras)
    return record


def delete(camera_id: str) -> bool:
    with _LOCK:
        cameras = load_all()
        if camera_id not in cameras:
            return False
        del cameras[camera_id]
        _write(cameras)
    return True


def _write(cameras: dict[str, dict[str, Any]]) -> None:
    path = calibration_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    header = ("# Solved camera positions. Written by pyBravo; specific to this lab's camera mounts.\n"
              "# Not tracked in git. Delete a camera's entry to make it uncalibrated.\n")
    partial.write_text(header + yaml.safe_dump({"cameras": cameras}, sort_keys=True), encoding="utf-8")
    partial.replace(path)
