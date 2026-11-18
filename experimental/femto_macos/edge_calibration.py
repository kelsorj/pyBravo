"""Test independently observed pad edges as additional camera-pose references.

Edges constrain image geometry through known world endpoints. They do not
decode a depth signal, and their model lengths are never reported as distances
independently measured by the sensor. All fits are offline and agent-free.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from scipy.optimize import least_squares

from experimental.femto_macos import metric_reference as metric


def _edges(values: list[dict]) -> list[dict]:
    if not values:
        raise ValueError("At least one independently observed edge is required")
    result = []
    seen = set()
    for value in values:
        identity = value.get("id")
        if not isinstance(identity, str) or not identity or identity in seen:
            raise ValueError("Edge IDs must be nonempty unique strings")
        seen.add(identity)
        world = np.asarray(value["world_endpoints_mm"], dtype=float)
        pixels = np.asarray(value["pixel_endpoints_px"], dtype=float)
        sigma = float(value.get("sigma_px", 3.0))
        if world.shape != (2, 3) or pixels.shape != (2, 2):
            raise ValueError("Every edge needs two 3D world and two native image endpoints")
        if not np.isfinite(world).all() or not np.isfinite(pixels).all() or not math.isfinite(sigma):
            raise ValueError("Edge observations and uncertainty must be finite")
        if not 0.1 <= sigma <= 100:
            raise ValueError("Edge pixel uncertainty must be between 0.1 and 100")
        if np.any(pixels < 0) or np.any(pixels >= [640, 576]):
            raise ValueError("Edge endpoints must lie in the native 640 x 576 image")
        if np.linalg.norm(world[1] - world[0]) <= 1e-6 or np.linalg.norm(pixels[1] - pixels[0]) <= 1e-6:
            raise ValueError("An edge must have nonzero world and image length")
        result.append({**value, "world_endpoints_mm": world.tolist(), "pixel_endpoints_px": pixels.tolist(),
                       "sigma_px": sigma, "model_length_mm": float(np.linalg.norm(world[1] - world[0])),
                       "sensor_distance_measured": False})
    return result


def _observations(world: np.ndarray, pixels: np.ndarray, edges: list[dict],
                  marker_sigma_px: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[dict]]:
    # Multiple coloured strokes can share one physical corner. Do not count
    # their endpoints as independent or reduce sigma by sqrt(observation count).
    groups: dict[tuple, list[tuple]] = {}
    for edge in edges:
        for point, pixel in zip(edge["world_endpoints_mm"], edge["pixel_endpoints_px"], strict=True):
            groups.setdefault(tuple(np.round(point, 9)), []).append((point, pixel, edge["sigma_px"], edge["id"]))
    corners = []
    for observations in groups.values():
        locations = np.asarray([item[1] for item in observations])
        location = np.mean(locations, axis=0)
        scatter = float(np.linalg.norm(locations - location, axis=1).max())
        corners.append({"world_mm": observations[0][0], "pixel_px": location.tolist(),
                        "sigma_px": max(scatter, max(item[2] for item in observations)),
                        "source_edges": [item[3] for item in observations],
                        "shared_observation_count": len(observations)})
    if not corners:
        return world, pixels, np.full(len(world), marker_sigma_px), []
    return (np.vstack((world, [item["world_mm"] for item in corners])),
            np.vstack((pixels, [item["pixel_px"] for item in corners])),
            np.r_[np.full(len(world), marker_sigma_px), [item["sigma_px"] for item in corners]], corners)


def fit_weighted_camera(world: Any, pixels: Any, sigma_px: Any) -> dict:
    """Fit the same bounded optical model, weighting each observed corner."""
    world, pixels, sigma = np.asarray(world, float), np.asarray(pixels, float), np.asarray(sigma_px, float)
    if world.ndim != 2 or world.shape[1] != 3 or len(world) < 8 or pixels.shape != (len(world), 2):
        raise ValueError("Eight or more matching world/image coordinates are required")
    if sigma.shape != (len(world),) or not np.isfinite(sigma).all() or np.any(sigma <= 0):
        raise ValueError("Each observation needs finite positive pixel uncertainty")
    if not np.isfinite(world).all() or not np.isfinite(pixels).all():
        raise ValueError("World/image coordinates must be finite")
    for points in (world, pixels):
        singular = np.linalg.svd(points - points.mean(axis=0), compute_uv=False)
        if singular[1] < 1e-6 * max(singular[0], 1):
            raise ValueError("References must span an area")
    models = []
    for sense in (-1, 1):
        frame = np.diag([1.0, 1.0, float(sense)])

        def residual(parameters):
            prediction, camera, _ = metric._project(parameters, world, frame, metric.IMAGE_CENTER)
            difference = (prediction - pixels) / sigma[:, None]
            behind = camera[:, 2] <= 0
            difference[behind] += np.sign(difference[behind] + 1e-9) * 1e4
            return np.nan_to_num(difference.ravel(), nan=1e12, posinf=1e12, neginf=-1e12)

        best = None
        for initial in metric._starts(world @ frame, pixels, metric.IMAGE_CENTER):
            solved = least_squares(residual, initial,
                                   bounds=(np.r_[np.full(6, -np.inf), math.log(metric.FOCAL_BOUNDS_PX[0]), metric.RADIAL_BOUNDS[0]],
                                           np.r_[np.full(6, np.inf), math.log(metric.FOCAL_BOUNDS_PX[1]), metric.RADIAL_BOUNDS[1]]),
                                   x_scale="jac", max_nfev=1000, ftol=1e-11, xtol=1e-11, gtol=1e-9)
            if not solved.success or not np.isfinite(solved.x).all():
                continue
            values = solved.x
            prediction, camera, monotonic = metric._project(values, world, frame, metric.IMAGE_CENTER)
            rotation = cv2.Rodrigues(values[:3])[0]
            transform = rotation @ frame
            eye = -transform.T @ values[3:6]
            if np.any(camera[:, 2] <= 1e-9) or np.any(monotonic <= 0) or eye[2] < world[:, 2].mean():
                continue
            error = np.linalg.norm(prediction - pixels, axis=1)
            weighted = float(np.sqrt(np.mean((error / sigma) ** 2)))
            focal = math.exp(float(values[6]))
            bound = (min(abs(focal - value) for value in metric.FOCAL_BOUNDS_PX) < 1e-3
                     or min(abs(values[7] - value) for value in metric.RADIAL_BOUNDS) < 1e-5)
            model = {
                "name": "edge_weighted_fixed_center_square_pixel_pose_one_radial",
                "focal_px": focal, "principal_point_px": list(metric.IMAGE_CENTER),
                "radial_k": float(values[7]), "radial_scale_px": metric.RADIAL_SCALE_PX,
                "proper_rotation": rotation.tolist(), "machine_frame_reflection": frame.tolist(),
                "machine_to_camera": transform.tolist(), "translation_mm": values[3:6].tolist(),
                "camera_position_machine_mm": eye.tolist(), "mirrored_image": sense == 1,
                "parameter_at_bound": bool(bound), "minimum_training_radial_derivative": float(monotonic.min()),
                "fit": {"rms_px": float(np.sqrt(np.mean(error ** 2))), "max_px": float(error.max()),
                        "weighted_rms_in_sigma": weighted},
            }
            if best is None or weighted < best["fit"]["weighted_rms_in_sigma"]:
                best = model
        if best is not None:
            models.append(best)
    if not models:
        raise ValueError("No valid bounded weighted camera fit")
    best = min(models, key=lambda model: model["fit"]["weighted_rms_in_sigma"])
    _, singular, axes = np.linalg.svd(world - world.mean(axis=0), full_matrices=False)
    normal_alignment = abs(float(np.asarray(best["machine_to_camera"])[2] @ axes[-1]))
    frontal_plane = singular[-1] / math.sqrt(len(world)) < 1.0 and normal_alignment > 0.94
    return {**best, "frontal_plane_focal_distance_ambiguity": bool(frontal_plane),
            "view_plane_normal_cosine": normal_alignment}


def _errors(model: dict, world: Any, pixels: Any) -> dict:
    predicted = metric.project_model(model, world)
    distance = np.linalg.norm(predicted - np.asarray(pixels), axis=1)
    return {"rms_px": float(np.sqrt(np.mean(distance ** 2))), "max_px": float(distance.max()),
            "predicted_pixels": predicted.tolist(), "endpoint_errors_px": distance.tolist()}


def analyze_edges(alignment: dict, edges: list[dict], marker_sigma_px: float = 1.0) -> dict:
    """Compare marker-only and edge-constrained fits, withholding whole features.

    Endpoint correspondence is supplied explicitly. No endpoint order, edge
    height, or marker identity is adjusted to improve any held-out result.
    """
    if not math.isfinite(marker_sigma_px) or marker_sigma_px <= 0:
        raise ValueError("Marker pixel uncertainty must be finite and positive")
    edges = _edges(edges)
    world, pixels, ids, centers = metric._references(alignment)
    baseline = metric.fit_camera(world, pixels)
    all_world, all_pixels, sigma, corners = _observations(world, pixels, edges, marker_sigma_px)
    combined = fit_weighted_camera(all_world, all_pixels, sigma)
    edge_errors = []
    for edge in edges:
        edge_errors.append({"edge": edge["id"],
                            "baseline": _errors(baseline, edge["world_endpoints_mm"], edge["pixel_endpoints_px"]),
                            "combined": _errors(combined, edge["world_endpoints_mm"], edge["pixel_endpoints_px"])})
    marker_holdouts = []
    for marker in sorted(centers):
        train = ids != marker
        item = {"marker": marker, "passed": False}
        try:
            before = metric.fit_camera(world[train], pixels[train])
            train_world, train_pixels, train_sigma, _ = _observations(world[train], pixels[train], edges, marker_sigma_px)
            after = fit_weighted_camera(train_world, train_pixels, train_sigma)
            item.update({"baseline": _errors(before, world[~train], pixels[~train]),
                         "combined": _errors(after, world[~train], pixels[~train]),
                         "ranges": metric.marker_ranges(after, centers), "model": after})
            item["passed"] = (item["combined"]["rms_px"] <= 3 and item["combined"]["max_px"] <= 6
                              and not after["parameter_at_bound"] and not after["frontal_plane_focal_distance_ambiguity"])
        except (ValueError, cv2.error) as exc:
            item["reason"] = str(exc)
        marker_holdouts.append(item)
    edge_holdouts = []
    for edge in edges:
        others = [item for item in edges if item["id"] != edge["id"]]
        train_world, train_pixels, train_sigma, remaining_corners = _observations(world, pixels, others, marker_sigma_px)
        held_world = np.asarray(edge["world_endpoints_mm"])
        shared = sum(any(np.linalg.norm(point - item["world_mm"]) < 1e-8 for item in remaining_corners) for point in held_world)
        item = {"edge": edge["id"], "passed": False, "shared_endpoints_retained": shared}
        try:
            fitted = fit_weighted_camera(train_world, train_pixels, train_sigma)
            item.update({"prediction": _errors(fitted, held_world, edge["pixel_endpoints_px"]),
                         "ranges": metric.marker_ranges(fitted, centers), "model": fitted})
            item["passed"] = (item["prediction"]["rms_px"] <= 3 * edge["sigma_px"]
                              and item["prediction"]["max_px"] <= 6 * edge["sigma_px"] and not fitted["parameter_at_bound"]
                              and not fitted["frontal_plane_focal_distance_ambiguity"])
        except (ValueError, cv2.error) as exc:
            item["reason"] = str(exc)
        edge_holdouts.append(item)
    baseline_marker_fit = _errors(baseline, world, pixels)
    combined_marker_fit = _errors(combined, world, pixels)
    local_pass = (combined_marker_fit["rms_px"] <= 3 and combined_marker_fit["max_px"] <= 6
                  and all(item["passed"] for item in marker_holdouts + edge_holdouts)
                  and not combined["parameter_at_bound"] and not combined["frontal_plane_focal_distance_ambiguity"])
    return {
        "schema_version": 1, "kind": "experimental_pad_edge_reference", "status": "provisional_reference" if local_pass else "limited",
        "sensor_calibrated": False, "calibrated_depth_available": False, "sensor_depth_measured": False,
        "production_calibration_written": False, "independent_physical_validation": False,
        "edges": edges, "edge_corner_observations": corners,
        "baseline": {"model": baseline, "marker_fit": baseline_marker_fit, "ranges": metric.marker_ranges(baseline, centers)},
        "combined": {"model": combined, "marker_fit": combined_marker_fit, "ranges": metric.marker_ranges(combined, centers)},
        "edge_errors": edge_errors, "marker_holdouts": marker_holdouts, "edge_holdouts": edge_holdouts,
        "local_validation_passed": local_pass,
        "thresholds": {"marker_rms_px": 3.0, "marker_max_px": 6.0, "edge_rms_in_sigma": 3.0, "edge_max_in_sigma": 6.0},
        "weighting": {"marker_sigma_px": marker_sigma_px,
                      "uncertainty_interpretation": "Declared fitting scales, not independently measured standard deviations or confidence intervals",
                      "shared_edge_corners": "one mean position, no precision gain; sigma at least largest input sigma or scatter"},
        "assumptions": ["Edge world endpoints and their order identify the same physical features as image observations",
                        "Annotated image endpoints are approximate and retain their stated pixel uncertainty",
                        "Shared red/orange corner observations are correlated and count once in fitting",
                        "An edge holdout can retain a shared endpoint observed by a different edge",
                        "World dimensions are model inputs, not independently measured sensor distances",
                        "The fixed-center optical model and near-planar references remain provisional"],
        "provenance": alignment.get("provenance", {}),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alignment", type=Path)
    parser.add_argument("edges", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    alignment_bytes, edge_bytes = args.alignment.read_bytes(), args.edges.read_bytes()
    report = analyze_edges(json.loads(alignment_bytes), json.loads(edge_bytes))
    report["input_sha256"] = {"alignment": hashlib.sha256(alignment_bytes).hexdigest(), "edges": hashlib.sha256(edge_bytes).hexdigest()}
    output = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        with args.output.open("x") as handle:
            handle.write(output)
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
