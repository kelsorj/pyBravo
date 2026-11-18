"""Provisional metric references from printed labels, never sensor depth.

Known marker dimensions can place a camera under an explicit optical model.
Those ranges are useful reference candidates for a future depth decoder; they
are not measurements made by that decoder or an independently validated camera
calibration. This module only uses retained image/world correspondences.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from scipy.optimize import least_squares

from pybravo.vision import deck_cards

FOCAL_BOUNDS_PX = (128.0, 2560.0)
FOCAL_STARTS_PX = (320.0, 640.0, 1280.0)
RADIAL_BOUNDS = (-0.15, 0.4)
RADIAL_STARTS = (-0.1, 0.0, 0.2)
IMAGE_CENTER = (320.0, 288.0)
RADIAL_SCALE_PX = 320.0


def _camera(parameters: np.ndarray, world: np.ndarray, frame: np.ndarray) -> np.ndarray:
    rotation = cv2.Rodrigues(parameters[:3])[0] @ frame
    return world @ rotation.T + parameters[3:6]


def _project(parameters: np.ndarray, world: np.ndarray, frame: np.ndarray,
             center: tuple[float, float]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    camera = _camera(parameters, world, frame)
    denominator = camera[:, 2:3]
    safe = np.where(np.abs(denominator) < 1e-9, 1e-9, denominator)
    uv = math.exp(float(parameters[6])) * camera[:, :2] / safe / RADIAL_SCALE_PX
    radius2 = np.sum(uv ** 2, axis=1, keepdims=True)
    pixels = uv * (1.0 + parameters[7] * radius2) * RADIAL_SCALE_PX + np.asarray(center)
    return pixels, camera, (1.0 + 3.0 * parameters[7] * radius2).ravel()


def project_model(model: dict, world: Any) -> np.ndarray:
    """Forward projection under this model, refusing invalid radial/depth domains."""
    points = np.asarray(world, dtype=float)
    if points.ndim != 2 or points.shape[1] != 3 or not np.isfinite(points).all():
        raise ValueError("Projection needs finite N x 3 world points")
    camera = points @ np.asarray(model["machine_to_camera"]).T + np.asarray(model["translation_mm"])
    if np.any(camera[:, 2] <= 1e-9):
        raise ValueError("A reference lies at or behind the candidate camera")
    uv = model["focal_px"] * camera[:, :2] / camera[:, 2:3] / RADIAL_SCALE_PX
    radius2 = np.sum(uv ** 2, axis=1, keepdims=True)
    if np.any(1 + 3 * model["radial_k"] * radius2 <= 0):
        raise ValueError("A reference leaves the monotonic radial domain")
    result = uv * (1 + model["radial_k"] * radius2) * RADIAL_SCALE_PX + np.asarray(model["principal_point_px"])
    if not np.isfinite(result).all():
        raise ValueError("Projection is not finite")
    return result


def _starts(world: np.ndarray, pixels: np.ndarray, center: tuple[float, float]):
    for focal in FOCAL_STARTS_PX:
        intrinsic = np.array([[focal, 0, center[0]], [0, focal, center[1]], [0, 0, 1.0]])
        guesses = []
        try:
            ok, rotation, translation = cv2.solvePnP(world, pixels, intrinsic, None, flags=cv2.SOLVEPNP_EPNP)
            if ok:
                guesses.append((rotation, translation))
            # IPPE needs exactly planar input. This is an initial guess only;
            # refinement and all diagnostics retain the original world Z.
            flat = world.copy()
            flat[:, 2] = world[:, 2].mean()
            count, rotations, translations, _ = cv2.solvePnPGeneric(
                flat, pixels, intrinsic, None, flags=cv2.SOLVEPNP_IPPE)
            guesses.extend(zip(rotations[:count], translations[:count]))
        except cv2.error:
            pass
        for (rotation, translation), radial in itertools.product(guesses, RADIAL_STARTS):
            parameters = np.r_[rotation.ravel(), translation.ravel(), math.log(focal), radial]
            if np.isfinite(parameters).all():
                yield parameters


def fit_camera(world: Any, pixels: Any, center: tuple[float, float] = IMAGE_CENTER) -> dict:
    """Fit fixed-center, square-pixel pose with one bounded radial term.

    Both image senses are searched. A proper rotation is fitted in each trial's
    coordinate frame; the explicit machine-frame reflection is kept separately.
    The camera is assumed to be above the known deck references.
    """
    world, pixels = np.asarray(world, dtype=float), np.asarray(pixels, dtype=float)
    if world.ndim != 2 or world.shape[1] != 3 or pixels.shape != (len(world), 2) or len(world) < 8:
        raise ValueError("At least eight matching 3D/world and 2D/image points are required")
    if np.asarray(center).shape != (2,):
        raise ValueError("The principal point must contain exactly two pixel coordinates")
    if not np.isfinite(world).all() or not np.isfinite(pixels).all() or not np.isfinite(center).all():
        raise ValueError("Camera references and principal point must be finite")
    for points in (world, pixels):
        spread = np.linalg.svd(points - points.mean(axis=0), compute_uv=False)
        if spread[1] < 1e-6 * max(spread[0], 1):
            raise ValueError("References must span an area rather than a line")
    models = []
    for sense in (-1, 1):
        frame = np.diag([1.0, 1.0, float(sense)])
        best = None

        def residual(parameters):
            predicted, camera, _ = _project(parameters, world, frame, center)
            difference = predicted - pixels
            behind = camera[:, 2] <= 0
            difference[behind] += np.sign(difference[behind] + 1e-9) * 1e4
            return np.nan_to_num(difference.ravel(), nan=1e12, posinf=1e12, neginf=-1e12)

        for guess in _starts(world @ frame, pixels, center):
            solved = least_squares(
                residual, guess,
                bounds=(np.r_[np.full(6, -np.inf), math.log(FOCAL_BOUNDS_PX[0]), RADIAL_BOUNDS[0]],
                        np.r_[np.full(6, np.inf), math.log(FOCAL_BOUNDS_PX[1]), RADIAL_BOUNDS[1]]),
                x_scale="jac", max_nfev=1000, ftol=1e-11, xtol=1e-11, gtol=1e-9)
            if not solved.success or not np.isfinite(solved.x).all():
                continue
            parameters = solved.x
            predicted, camera, monotonic = _project(parameters, world, frame, center)
            rotation = cv2.Rodrigues(parameters[:3])[0]
            transform = rotation @ frame
            eye = -transform.T @ parameters[3:6]
            if np.any(camera[:, 2] <= 1e-9) or np.any(monotonic <= 0) or eye[2] < world[:, 2].mean():
                continue
            errors = np.linalg.norm(predicted - pixels, axis=1)
            rms = float(np.sqrt(np.mean(errors ** 2)))
            focal = math.exp(float(parameters[6]))
            at_bound = (min(abs(focal - b) for b in FOCAL_BOUNDS_PX) < 1e-3
                        or min(abs(parameters[7] - b) for b in RADIAL_BOUNDS) < 1e-5)
            model = {
                "name": "fixed_center_square_pixel_pose_one_radial",
                "focal_px": focal, "principal_point_px": list(center), "radial_k": float(parameters[7]),
                "radial_scale_px": RADIAL_SCALE_PX, "proper_rotation": rotation.tolist(),
                "machine_frame_reflection": frame.tolist(), "machine_to_camera": transform.tolist(),
                "machine_to_camera_determinant": float(np.linalg.det(transform)),
                "translation_mm": parameters[3:6].tolist(), "camera_position_machine_mm": eye.tolist(),
                "mirrored_image": sense == 1, "parameter_at_bound": bool(at_bound),
                "minimum_training_radial_derivative": float(monotonic.min()),
                "fit": {"rms_px": rms, "max_px": float(errors.max())},
                "optimizer_success": True,
            }
            if best is None or rms < best["fit"]["rms_px"]:
                best = model
        if best is not None:
            models.append(best)
    if not models:
        raise ValueError("No converged above-deck camera fit with positive depth and monotonic distortion")
    best = min(models, key=lambda model: model["fit"]["rms_px"])
    _, singular, axes = np.linalg.svd(world - world.mean(axis=0), full_matrices=False)
    normal_alignment = abs(float(np.asarray(best["machine_to_camera"])[2] @ axes[-1]))
    frontal_plane = singular[-1] / math.sqrt(len(world)) < 1.0 and normal_alignment > 0.94
    return {**best, "frontal_plane_focal_distance_ambiguity": bool(frontal_plane),
            "view_plane_normal_cosine": normal_alignment,
            "parity_candidates": [{"mirrored_image": item["mirrored_image"],
            "rms_px": item["fit"]["rms_px"], "parameter_at_bound": item["parameter_at_bound"],
            "camera_position_machine_mm": item["camera_position_machine_mm"]} for item in models]}


def _references(alignment: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict]:
    selected = [marker for marker in alignment["markers"] if marker.get("accepted") is True]
    accepted = {marker["id"]: marker for marker in selected}
    if len(accepted) != len(selected):
        raise ValueError("Accepted marker IDs must be unique")
    if len(accepted) < 3:
        raise ValueError("At least three distinct accepted flat markers are required")
    for marker in selected:
        identity = deck_cards.decode_marker_id(marker["id"])
        if identity != (marker["position"], marker["role"]) or marker["role"].startswith("standing"):
            raise ValueError("Accepted marker identity must match the canonical flat printed label")
    points = alignment["points"]
    ids = np.asarray([point["marker"] for point in points])
    if set(ids.tolist()) != set(accepted) or any(np.count_nonzero(ids == marker) != 4 for marker in accepted):
        raise ValueError("Exactly four world/image corners are required for each accepted marker")
    world = np.asarray([point["world"] for point in points], dtype=float)
    pixels = np.asarray([point["pixel"] for point in points], dtype=float)
    if world.shape != (len(points), 3) or pixels.shape != (len(points), 2):
        raise ValueError("Invalid world/image corner dimensions")
    if not np.isfinite(world).all() or not np.isfinite(pixels).all():
        raise ValueError("World/image corners must be finite")
    centers = {int(marker): {"position": int(accepted[marker]["position"]),
                           "world_mm": world[ids == marker].mean(axis=0).tolist()} for marker in accepted}
    return world, pixels, ids, centers


def marker_ranges(model: dict, centers: dict) -> list[dict]:
    """Model-derived optical-center range and axial Z at each known marker center."""
    result = []
    for marker, center in sorted(centers.items()):
        world = np.asarray(center["world_mm"])
        camera = np.asarray(model["machine_to_camera"]) @ world + np.asarray(model["translation_mm"])
        pixels = project_model(model, world.reshape(1, 3))[0]
        result.append({"marker": int(marker), "position": center["position"], "world_mm": world.tolist(),
                       "projected_center_px": pixels.tolist(), "camera_coordinates_mm": camera.tolist(),
                       "range_mm": float(np.linalg.norm(camera)), "axial_z_mm": float(camera[2]),
                       "source": "known_geometry_and_assumed_optics", "sensor_depth_measured": False})
    return result


def estimate_metric_reference(alignment: dict, include_sensitivity: bool = True) -> dict:
    """Generate a provisional range-reference report, without any depth decoding."""
    world, pixels, ids, centers = _references(alignment)
    model = fit_camera(world, pixels)
    ranges = marker_ranges(model, centers)
    holdouts = []
    for marker in sorted(centers):
        selected = ids == marker
        item = {"marker": marker, "passed": False, "rms_px": None, "max_px": None, "ranges": []}
        try:
            fitted = fit_camera(world[~selected], pixels[~selected])
            errors = np.linalg.norm(project_model(fitted, world[selected]) - pixels[selected], axis=1)
            item.update({"rms_px": float(np.sqrt(np.mean(errors ** 2))), "max_px": float(errors.max()),
                         "model": fitted, "ranges": marker_ranges(fitted, centers)})
            item["passed"] = (item["rms_px"] <= 3 and item["max_px"] <= 6
                              and not fitted["parameter_at_bound"])
        except (ValueError, cv2.error) as exc:
            item["reason"] = str(exc)
        holdouts.append(item)
    sensitivity = []
    if include_sensitivity:
        for center in ((304.0, 288.0), (336.0, 288.0), (320.0, 273.6), (320.0, 302.4)):
            item = {"principal_point_px": list(center), "ranges": []}
            try:
                fitted = fit_camera(world, pixels, center=center)
                item.update({"model": fitted, "ranges": marker_ranges(fitted, centers)})
            except (ValueError, cv2.error) as exc:
                item["reason"] = str(exc)
            sensitivity.append(item)
    distances = []
    for first, second in itertools.combinations(sorted(centers), 2):
        distances.append({"from_marker": first, "to_marker": second,
                          "center_distance_mm": math.dist(centers[first]["world_mm"], centers[second]["world_mm"]),
                          "source": "existing_deck_and_printed_label_geometry"})
    variation = []
    for original in ranges:
        marker = original["marker"]
        fold_values = [point["range_mm"] for fold in holdouts for point in fold["ranges"] if point["marker"] == marker]
        center_values = [point["range_mm"] for variant in sensitivity for point in variant["ranges"] if point["marker"] == marker]
        variation.append({"marker": marker, "estimate_range_mm": original["range_mm"],
                          "holdout_range_min_mm": min(fold_values) if fold_values else None,
                          "holdout_range_max_mm": max(fold_values) if fold_values else None,
                          "principal_point_range_min_mm": min(center_values) if center_values else None,
                          "principal_point_range_max_mm": max(center_values) if center_values else None,
                          "is_confidence_interval": False})
    spread = np.linalg.svd(world - world.mean(axis=0), compute_uv=False)
    validation_passed = (model["fit"]["rms_px"] <= 3 and not model["parameter_at_bound"]
                         and not model["frontal_plane_focal_distance_ambiguity"]
                         and all(item["passed"] for item in holdouts))
    return {
        "schema_version": 1, "kind": "experimental_femto_metric_reference",
        "status": "provisional_reference", "distance_sensor_calibrated": False,
        "sensor_depth_measured": False, "production_calibration_written": False,
        "independent_physical_validation": False, "model": model,
        "marker_ranges": ranges, "inter_marker_distances": distances,
        "validation": {"method": "leave_one_whole_marker_out", "passed": validation_passed,
                       "results": holdouts, "rms_threshold_px": 3, "max_threshold_px": 6},
        "principal_point_sensitivity": sensitivity, "range_variation": variation,
        "geometry": {"z_span_mm": float(np.ptp(world[:, 2])),
                     "best_plane_rms_mm": float(spread[-1] / math.sqrt(len(world))),
                     "nearly_planar": bool(spread[-1] / math.sqrt(len(world)) < 1.0)},
        "assumptions": [
            "Printed marker coordinates come from the existing deck model, not an independent depth measurement",
            "Printed labels have their specified physical dimensions, without printer scaling",
            "Cards are seated flat and unturned at their configured positions",
            "Square pixels and zero skew; principal point fixed to the image center for the main fit",
            "One radial term is an assumed lens model, not factory calibration",
            "The candidate camera is above the known deck references",
            "Nearly coplanar references cannot establish general 3D accuracy",
            "Holdouts and principal-point perturbations are sensitivity checks, not confidence intervals",
        ],
        "bounds": {"focal_px": list(FOCAL_BOUNDS_PX), "radial_k": list(RADIAL_BOUNDS)},
        "source_alignment_status": alignment.get("status"),
        "provenance": alignment.get("provenance", {}),
    }


def analyze_alignment(alignment_report: dict, include_sensitivity: bool = True) -> dict:
    """Browser-facing metric reference report; sensor calibration remains false."""
    report = estimate_metric_reference(alignment_report, include_sensitivity=include_sensitivity)
    references = []
    for item, variation in zip(report["marker_ranges"], report["range_variation"]):
        values = [item["range_mm"]] + [variation[key] for key in (
            "holdout_range_min_mm", "holdout_range_max_mm",
            "principal_point_range_min_mm", "principal_point_range_max_mm") if variation[key] is not None]
        references.append({**item, "range_min_mm": min(values), "range_max_mm": max(values),
                           "range_interval_kind": "diagnostic_sensitivity_extent",
                           "is_confidence_interval": False})
    messages = ["Distances come from known marker geometry and an assumed optical model; sensor depth is not decoded."]
    if not report["validation"]["passed"]:
        messages.append("Camera-fit checks do not establish accuracy; these ranges are provisional reference candidates.")
    if report["geometry"]["nearly_planar"]:
        messages.append("The references are nearly coplanar; accuracy away from their plane remains unverified.")
    if report["model"]["frontal_plane_focal_distance_ambiguity"]:
        messages.append("The view is nearly frontal to a plane; focal length and camera distance are not independently established.")
    return {**report, "sensor_calibrated": False, "references": references,
            "image_fit_rms_px": report["model"]["fit"]["rms_px"],
            "camera_model": report["model"], "messages": messages}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alignment_report", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    raw = args.alignment_report.read_bytes()
    report = analyze_alignment(json.loads(raw))
    report["source_alignment_sha256"] = hashlib.sha256(raw).hexdigest()
    output = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        with args.output.open("x") as handle:
            handle.write(output)
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
