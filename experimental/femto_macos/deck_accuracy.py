"""Automatic, model-referenced deck measurements from saved metric snapshots.

Printed labels identify positions and determine a rigid optical pose. Sensor
depth is never rescaled to make the deck agree. Whole positions are withheld
when evaluating pose and height accuracy. Physical edge observations require
a measured transition away from the fitted top plane; printed contrast alone
is insufficient. This module opens neither camera nor robot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import yaml
from scipy.optimize import least_squares

from experimental.femto_macos.deck_reference import canonical_deck_scene
from experimental.femto_macos.depth_modes import get_mode
from experimental.femto_macos.factory_geometry import FactoryGeometry, load_factory_geometry
from pybravo.profile.profile import BravoProfile
from pybravo.vision.card_reader import marker_points, read_markers
from pybravo.web.vision_scene import card_origins

MIN_FRAMES = 3
MIN_MARKER_FRACTION = .6
MIN_EDGE_FRACTION = .75
MAX_MARKER_JITTER_PX = 1.0
MAX_HOLDOUT_RMS_PX = 2.0
MAX_HEIGHT_ERROR_MM = 3.0


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_hash(value: Any) -> str:
    return _hash(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def amplitude_contrasts(amplitude: np.ndarray) -> list[np.ndarray]:
    """Deterministic views of one observation; these never count as extra frames."""
    array = np.asarray(amplitude, dtype=np.float32)
    images = []
    for data in (array, np.log1p(array)):
        low, high = np.percentile(data, [1, 99])
        image = np.uint8(np.clip((data - low) / max(float(high - low), 1e-6), 0, 1) * 255)
        images.append(image)
    images.append(cv2.createCLAHE(clipLimit=2., tileGridSize=(8, 8)).apply(images[0]))
    return images


def detect_temporal_markers(amplitudes: list[np.ndarray]) -> tuple[list[dict], list[dict]]:
    """One vote per source frame; ambiguous/mirrored detections cannot vote."""
    by_id: dict[int, list[dict]] = {}
    for frame_index, amplitude in enumerate(amplitudes):
        found: dict[int, dict] = {}
        for image in amplitude_contrasts(amplitude):
            detected = read_markers(image)
            if detected["mirrored"]:
                continue
            for marker in detected["markers"]:
                if not marker["role"].startswith("standing"):
                    found.setdefault(marker["id"], marker)
        for marker_id, marker in found.items():
            by_id.setdefault(marker_id, []).append({**marker, "frame_index": frame_index})
    needed = max(MIN_FRAMES, math.ceil(MIN_MARKER_FRACTION * len(amplitudes)))
    accepted, rejected = [], []
    for marker_id, observations in sorted(by_id.items()):
        quads = np.asarray([item["corners"] for item in observations])
        median = np.median(quads, axis=0)
        jitter = float(np.sqrt(np.mean((quads - median) ** 2)))
        item = {**observations[0], "corners": median.tolist(), "temporal_frames": len(observations),
                "jitter_rms_px": jitter, "frame_indices": [item["frame_index"] for item in observations]}
        item.pop("frame_index")
        item["accepted"] = len(observations) >= needed and jitter <= MAX_MARKER_JITTER_PX
        item["reasons"] = ([] if len(observations) >= needed else ["insufficient_distinct_temporal_support"])
        if jitter > MAX_MARKER_JITTER_PX:
            item["reasons"].append("marker_corner_jitter")
        (accepted if item["accepted"] else rejected).append(item)
    return accepted, rejected


def fit_factory_pose(world_mm: Any, pixels: Any, geometry: FactoryGeometry) -> dict:
    """Fit six rigid parameters only; fixed factory optics and scale."""
    world, pixel = np.asarray(world_mm, float), np.asarray(pixels, float)
    if world.ndim != 2 or world.shape[1:] != (3,) or pixel.shape != (len(world), 2) or len(world) < 8:
        raise ValueError("At least eight 3D-to-image correspondences are required")
    if not np.isfinite(world).all() or not np.isfinite(pixel).all():
        raise ValueError("Pose correspondences must be finite")
    rays, valid = geometry.rays(pixel)
    if not valid.all():
        raise ValueError("A marker lies outside the factory projection domain")
    # Machine X right, Y toward the operator and Z up form a LEFT-handed
    # frame (see pybravo.vision.pose). Factory optical camera XYZ is right-
    # handed. This fixed reflection is a coordinate conversion, not a fitted
    # mirror setting. Missing it produces a convincing below-deck solution.
    machine_frame = np.diag([1., 1., -1.])
    right_handed_world = world @ machine_frame
    guesses = []
    for method in (cv2.SOLVEPNP_SQPNP, cv2.SOLVEPNP_EPNP):
        try:
            success, rotation, translation = cv2.solvePnP(np.ascontiguousarray(right_handed_world),
                np.ascontiguousarray(rays[:, :2]), np.eye(3), None, flags=method)
            if success:
                guesses.append(np.r_[rotation.ravel(), translation.ravel()])
        except cv2.error:
            continue
    if not guesses:
        raise ValueError("Rigid factory pose could not be initialized")

    def residual(parameters: np.ndarray) -> np.ndarray:
        rotation = cv2.Rodrigues(parameters[:3])[0] @ machine_frame
        predicted, good = geometry.project(world @ rotation.T + parameters[3:])
        difference = np.nan_to_num(predicted - pixel, nan=1e4, posinf=1e4, neginf=-1e4)
        difference[~good] = 1e4
        return difference.ravel()

    fitted = [least_squares(residual, guess, max_nfev=400, ftol=1e-11, xtol=1e-11, gtol=1e-11)
              for guess in guesses]
    best = min(fitted, key=lambda result: np.sum(residual(result.x) ** 2))
    rotation, translation = cv2.Rodrigues(best.x[:3])[0] @ machine_frame, best.x[3:]
    error = residual(best.x).reshape(-1, 2)
    if not best.success or np.any((world @ rotation.T + translation)[:, 2] <= 0):
        raise ValueError("Rigid pose failed convergence or cheirality")
    return {"machine_to_camera": rotation.tolist(), "translation_mm": translation.tolist(),
            "machine_frame_reflection": machine_frame.tolist(),
            "machine_to_camera_determinant": float(np.linalg.det(rotation)),
            "camera_position_machine_mm": (-rotation.T @ translation).tolist(),
            "rms_px": float(np.sqrt(np.mean(np.sum(error ** 2, axis=1)))),
            "max_px": float(np.max(np.linalg.norm(error, axis=1))),
            "parameters_fitted": "rigid rotation and translation only; factory optics and depth scale fixed"}


def _camera(points: Any, pose: dict) -> np.ndarray:
    return np.asarray(points) @ np.asarray(pose["machine_to_camera"]).T + pose["translation_mm"]


def _project(points: Any, pose: dict, geometry: FactoryGeometry) -> tuple[np.ndarray, np.ndarray]:
    return geometry.project(_camera(points, pose))


def fit_depth_plane(points: Any) -> dict:
    """Robust measured plane, never constrained to the CAD height or normal."""
    xyz = np.asarray(points, float)
    if xyz.ndim != 2 or xyz.shape[1:] != (3,) or len(xyz) < 40 or not np.isfinite(xyz).all():
        raise ValueError("A plane requires at least forty finite measured points")
    # Deterministic RANSAC avoids a distant background surface distorting the
    # first least-squares normal when a small pad is partly occluded.
    rng = np.random.default_rng(2049)
    subset = xyz[np.linspace(0, len(xyz) - 1, min(len(xyz), 1500)).astype(int)]
    best = np.zeros(len(subset), bool)
    for _ in range(120):
        a, b, c = subset[rng.choice(len(subset), 3, replace=False)]
        normal = np.cross(b - a, c - a)
        length = np.linalg.norm(normal)
        if length < 1e-5:
            continue
        selected = abs((subset - a) @ (normal / length)) <= 2.
        if selected.sum() > best.sum():
            best = selected
    if best.sum() < 40 or best.mean() < .5:
        raise ValueError("No dominant measured top plane")
    center = subset[best].mean(axis=0)
    _, _, vectors = np.linalg.svd(subset[best] - center, full_matrices=False)
    selected = abs((xyz - center) @ vectors[-1]) <= 2.
    for _ in range(8):
        if selected.sum() < 40:
            raise ValueError("Too few measured plane inliers")
        center = xyz[selected].mean(axis=0)
        _, singular, vectors = np.linalg.svd(xyz[selected] - center, full_matrices=False)
        normal = vectors[-1]
        error = (xyz - center) @ normal
        robust = 1.4826 * float(np.median(abs(error[selected] - np.median(error[selected]))))
        updated = abs(error) <= max(1., min(3., 3 * robust))
        if np.array_equal(updated, selected):
            break
        selected = updated
    if selected.mean() < .5 or singular[1] < 2:
        raise ValueError("Measured plane is weakly supported or nearly a line")
    if normal[2] > 0:
        normal = -normal
    return {"center_camera_mm": center.tolist(), "normal_camera": normal.tolist(),
            "inliers": int(selected.sum()), "samples": len(xyz), "inlier_fraction": float(selected.mean()),
            "rms_mm": float(np.sqrt(np.mean(error[selected] ** 2))),
            "median_abs_residual_mm": float(np.median(abs(error[selected])))}


def _corners(box: dict) -> np.ndarray:
    x0, y0, _ = box["lower_mm"]
    x1, y1, z = box["upper_mm"]
    return np.asarray([[x0, y0, z], [x1, y0, z], [x1, y1, z], [x0, y1, z]])


def _surface_mask(box: dict, pose: dict, geometry: FactoryGeometry) -> np.ndarray:
    corners = _corners(box)
    world = np.concatenate([np.linspace(first, last, 31, endpoint=False)
                            for first, last in zip(corners, np.roll(corners, -1, axis=0))])
    pixels, valid = _project(world, pose, geometry)
    mask = np.zeros(geometry.image_shape, np.uint8)
    if valid.all() and np.max(abs(pixels)) < 10000:
        cv2.fillPoly(mask, [np.rint(pixels).astype(np.int32)], 1)
        mask = cv2.erode(mask, np.ones((9, 9), np.uint8))
    return mask.astype(bool)


def _plane_intersections(pixels: np.ndarray, plane: dict, geometry: FactoryGeometry) -> tuple[np.ndarray, np.ndarray]:
    rays, valid = geometry.rays(pixels)
    normal, center = np.asarray(plane["normal_camera"]), np.asarray(plane["center_camera_mm"])
    denominator = rays @ normal
    with np.errstate(divide="ignore", invalid="ignore"):
        axial = (center @ normal) / denominator
    valid &= (abs(denominator) > .02) & (axial > 0) & np.isfinite(axial)
    return np.where(valid[..., None], rays * axial[..., None], np.nan), valid


def _edge_observations(box: dict, pose: dict, geometry: FactoryGeometry,
                       plane: dict, depths: np.ndarray, ray_grid: np.ndarray) -> list[dict]:
    """Find where observed depth leaves the top plane on each projected side.

    Searching a strip uses CAD for identity only. Two valid depth samples must
    bracket a top-plane termination within three pixels. A missing-depth hole
    alone is never considered a physical edge. Endpoints are excluded.
    """
    corners = _corners(box)
    center_px = _project(corners.mean(axis=0)[None], pose, geometry)[0][0]
    center, normal = np.asarray(plane["center_camera_mm"]), np.asarray(plane["normal_camera"])
    signed_height = depths[..., None] * ray_grid[None] @ normal - center @ normal
    plane_dist = abs(signed_height)
    threshold = max(1.5, min(3., 4 * plane["median_abs_residual_mm"]))
    h, w = geometry.image_shape
    offsets = np.arange(-10., 12.01, .5)
    needed = max(MIN_FRAMES, math.ceil(MIN_EDGE_FRACTION * len(depths)))
    output = []
    for side, start, end in zip(("back", "right", "front", "left"), corners, np.roll(corners, -1, axis=0)):
        world = start + np.linspace(.1, .9, 49)[:, None] * (end - start)
        pixels, good = _project(world, pose, geometry)
        tangent = np.gradient(pixels, axis=0)
        lengths = np.linalg.norm(tangent, axis=1)
        normals = np.column_stack([-tangent[:, 1], tangent[:, 0]]) / np.maximum(lengths[:, None], 1e-9)
        inward = np.sum(normals * (pixels - center_px), axis=1) < 0
        normals[inward] *= -1
        strip = pixels[:, None] + offsets[None, :, None] * normals[:, None]
        good &= (np.min(strip[..., 0], axis=1) >= 0) & (np.max(strip[..., 0], axis=1) < w)
        good &= (np.min(strip[..., 1], axis=1) >= 0) & (np.max(strip[..., 1], axis=1) < h)
        item = {"side": side, "accepted": False, "observations": [],
                "canonical_length_mm": float(np.linalg.norm(end - start)), "reasons": []}
        if good.sum() < 15 or np.linalg.norm(pixels[-1] - pixels[0]) < 18:
            item["reasons"].append("insufficient_visible_edge")
            output.append(item)
            continue
        observations = []
        for sample in np.flatnonzero(good):
            x, y = np.clip(np.rint(strip[sample]).astype(int), [0, 0], [w - 1, h - 1]).T
            frame_offsets = []
            for frame in range(len(depths)):
                valid = depths[frame, y, x] > 0
                distance = plane_dist[frame, y, x]
                on = valid & (distance <= threshold)
                # A real outer top edge falls to a lower surface. A surface
                # ABOVE the pad is an occluder/locating feature, not an outer
                # pad boundary. Taking absolute plane distance here would
                # silently turn an occlusion into a shortened edge.
                off = valid & (signed_height[frame, y, x] <= -max(3., 2 * threshold))
                candidates = []
                for first in range(2, len(offsets) - 3):
                    if not on[first - 2:first + 1].all():
                        continue
                    for last in range(first + 1, min(first + 7, len(offsets) - 1)):
                        if off[last:last + 2].all() and not on[first + 1:last].any():
                            candidates.append((offsets[first] + offsets[last]) / 2)
                            break
                # Multiple separated transitions imply an occluder or another
                # surface. Do not select whichever agrees best with CAD.
                if candidates and np.ptp(candidates) <= 2:
                    frame_offsets.append(float(np.median(candidates)))
            if len(frame_offsets) >= needed and np.std(frame_offsets) <= 1.5:
                offset = float(np.median(frame_offsets))
                observations.append({"pixel_px": (pixels[sample] + offset * normals[sample]).tolist(),
                                     "offset_px": offset, "temporal_frames": len(frame_offsets),
                                     "jitter_px": float(np.std(frame_offsets))})
        if len(observations) < max(15, math.ceil(.6 * good.sum())):
            item["reasons"].append("insufficient_repeatable_measured_top_plane_termination")
        else:
            points, valid = _plane_intersections(np.asarray([v["pixel_px"] for v in observations]), plane, geometry)
            if valid.all():
                # Boundary brackets can include locating tabs or a nearby
                # surface. Fit the dominant observed straight segment without
                # importing either the CAD direction or its endpoints.
                rng = np.random.default_rng(2071)
                selected = np.zeros(len(points), bool)
                for _ in range(80):
                    a, b = points[rng.choice(len(points), 2, replace=False)]
                    direction = b - a
                    length = np.linalg.norm(direction)
                    if length < 5:
                        continue
                    inliers = np.linalg.norm(np.cross(points - a, direction / length), axis=1) <= 1.5
                    if inliers.sum() > selected.sum():
                        selected = inliers
                if selected.mean() < .75 or selected.sum() < 15:
                    item["reasons"].append("observed_boundary_not_straight")
                    item["diagnostic_observations"] = observations
                    output.append(item)
                    continue
                origin = points[selected].mean(axis=0)
                _, _, vectors = np.linalg.svd(points[selected] - origin, full_matrices=False)
                direction = vectors[0]
                residual = np.linalg.norm(np.cross(points[selected] - origin, direction), axis=1)
                rms = float(np.sqrt(np.mean(residual ** 2)))
                if rms <= 2.:
                    kept = [observation for observation, use in zip(observations, selected, strict=True) if use]
                    item.update(accepted=True, observations=kept, line_origin_camera_mm=origin.tolist(),
                                line_direction_camera=direction.tolist(), line_rms_mm=rms,
                                measured_camera_points_mm=points[selected].tolist(),
                                line_inlier_fraction=float(selected.mean()), rejected_line_samples=int((~selected).sum()),
                                median_offset_px=float(np.median([v["offset_px"] for v in kept])))
                else:
                    item["reasons"].append("observed_boundary_not_straight")
            else:
                item["reasons"].append("boundary_plane_intersection_invalid")
        output.append(item)
    return output


def _measure_outline(edges: list[dict], box: dict, pose: dict) -> dict:
    lines = {edge["side"]: edge for edge in edges if edge["accepted"]}
    corners = {}
    for longitudinal in ("back", "front"):
        for transverse in ("left", "right"):
            if longitudinal not in lines or transverse not in lines:
                continue
            a, b = lines[longitudinal], lines[transverse]
            origin_a, origin_b = np.asarray(a["line_origin_camera_mm"]), np.asarray(b["line_origin_camera_mm"])
            direction_a, direction_b = np.asarray(a["line_direction_camera"]), np.asarray(b["line_direction_camera"])
            matrix = np.column_stack([direction_a, -direction_b])
            if np.linalg.cond(matrix) > 20:
                continue
            t = np.linalg.lstsq(matrix, origin_b - origin_a, rcond=None)[0]
            corners[f"{longitudinal}-{transverse}"] = (origin_a + t[0] * direction_a + origin_b + t[1] * direction_b) / 2
    lengths = []
    for side in ("back", "front", "left", "right"):
        pair = ([f"{side}-left", f"{side}-right"] if side in ("back", "front")
                else [f"back-{side}", f"front-{side}"])
        if side not in lines or any(key not in corners for key in pair):
            continue
        measured = float(np.linalg.norm(corners[pair[0]] - corners[pair[1]]))
        expected = lines[side]["canonical_length_mm"]
        lengths.append({"side": side, "measured_mm": measured, "reference_mm": expected,
                        "error_mm": measured - expected, "error_percent": 100 * (measured / expected - 1),
                        "endpoint_corner_ids": pair,
                        "measurement_source": "observed central edge intersected with its two independently observed adjacent edges"})
    result = {"status": "measured" if len(corners) == 4 else "partial" if lengths else "unresolved",
              "lengths": lengths, "corners_camera_mm": {name: point.tolist() for name, point in corners.items()},
              "method": "unconstrained observed depth-boundary lines intersected on measured top plane"}
    if len(corners) != 4:
        result["reason"] = "remaining_adjacent_edges_not_independently_observed"
        return result
    measured_center = np.mean(list(corners.values()), axis=0)
    rotation = np.asarray(pose["machine_to_camera"])
    center_world = (measured_center - pose["translation_mm"]) @ rotation
    expected_center = _corners(box).mean(axis=0)
    return {**result, "center_world_mm": center_world.tolist(),
            "center_error_xyz_mm": (center_world - expected_center).tolist(),
            "corners_camera_mm": {name: point.tolist() for name, point in corners.items()}}


def _metadata(snapshot: Any) -> dict:
    if "metadata" in snapshot:
        value = snapshot["metadata"]
        if not isinstance(value, dict):
            raise ValueError("Snapshot metadata must be an object")
        return value
    raw = snapshot["metadata_json"]
    if isinstance(raw, np.ndarray):
        raw = raw.tobytes()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Snapshot metadata must be an object")
    return value


def analyze_deck_snapshots(snapshots: Any, profile_path: str | Path, nvram_path: str | Path,
                           *, mode: str = "wfov-binned") -> dict:
    """Measure a stationary burst; return JSON-safe evidence and explicit limits."""
    snapshots = list(snapshots)
    if not 1 <= len(snapshots) <= 120:
        raise ValueError("Expected one to 120 metric snapshots")
    geometry = load_factory_geometry(nvram_path, mode)
    scene = canonical_deck_scene(profile_path)
    profile_bytes = Path(profile_path).read_bytes()
    if _hash(profile_bytes) != scene["profile_sha256"]:
        raise ValueError("Profile changed during analysis")
    profile = BravoProfile._from_dict(yaml.safe_load(profile_bytes))
    origins = card_origins(SimpleNamespace(profile=profile, _teachpoints=profile.teachpoints, _deck=None))["cards"]
    depths, amplitudes, identities, metadatas = [], [], [], []
    seen = set()
    generations = set()
    streams = set()
    for snapshot in snapshots:
        metadata = _metadata(snapshot)
        if metadata.get("serial") != geometry.serial or metadata.get("depth_mode", metadata.get("mode")) != mode:
            raise ValueError("Snapshot camera or depth mode disagrees with factory geometry")
        if metadata.get("depth_quantity", "axial_z") != "axial_z":
            raise ValueError("Deck measurements require axial Z depth")
        calibration_hash = metadata.get("calibration_sha256", metadata.get("calibration_blob_sha256"))
        if calibration_hash is not None and calibration_hash != geometry.calibration_sha256:
            raise ValueError("Snapshot calibration differs from the supplied factory calibration")
        nested_geometry = metadata.get("factory_geometry")
        if isinstance(nested_geometry, dict):
            nested_hash = nested_geometry.get("calibration_blob_sha256", nested_geometry.get("calibration_sha256"))
            if nested_hash is not None and nested_hash != geometry.calibration_sha256:
                raise ValueError("Snapshot factory geometry differs from the supplied calibration")
        generation = metadata.get("generation")
        stream_id = metadata.get('stream_id')
        if stream_id is not None and not isinstance(stream_id, str):
            raise ValueError('Snapshot stream identity must be a string')
        streams.add(stream_id)
        if len(streams) > 1:
            raise ValueError('Snapshot burst crosses camera streams')
        if generation is not None:
            generations.add(generation)
            if len(generations) > 1:
                raise ValueError("Snapshot burst crosses camera connection generations")
        depth, amplitude = np.asarray(snapshot["depth_mm"]), np.asarray(snapshot["amplitude"])
        if depth.dtype != np.uint16 or amplitude.dtype != np.uint16 or depth.shape != geometry.image_shape or amplitude.shape != depth.shape:
            raise ValueError("Snapshot depth/amplitude must be uint16 arrays in the selected mode")
        identity = metadata.get("raw_sha256") or metadata.get("source_sha256")
        if not identity:
            identity = _hash(depth.tobytes() + amplitude.tobytes())
        if identity in seen:
            continue
        seen.add(identity)
        depths.append(depth.copy())
        amplitudes.append(amplitude.copy())
        identities.append(identity)
        metadatas.append(metadata)
    markers, rejected = detect_temporal_markers(amplitudes)
    points = [point for marker in markers for point in marker_points(marker, origins[str(marker["position"])])]
    report = {"schema_version": 1, "kind": "automatic_metric_deck_accuracy", "status": "unresolved",
              "factory_geometry": geometry.provenance(), "scene_sha256": scene["sha256"],
              "profile_sha256": scene["profile_sha256"], "frame_count": len(depths),
              "duplicate_frames": len(snapshots) - len(depths), "frame_identities": identities,
              "accepted_markers": markers, "rejected_markers": rejected, "pose": None,
              "position_holdouts": [], "positions": [], "marker_correspondences": [],
              "depth_scale_fitted": False, "production_calibration_written": False,
              "reference_kind": "configured_deck_CAD_and_profile_teachpoints",
              "thresholds": {"heldout_marker_rms_px": MAX_HOLDOUT_RMS_PX,
                             "heldout_plane_height_abs_mm": MAX_HEIGHT_ERROR_MM},
              "limitations": ["Printed cards assumed seated flat and unturned, zero thickness; their placement and printing accuracy limit the reference",
                              "The configured CAD/profile is a dimensional reference, not an independently traceable metrology standard",
                              "No depth scale or lens coefficient is fitted to the edges under test",
                              "Camera extrinsics and observations are valid only for this stationary camera/deck arrangement",
                              "Boundary lines extrapolate to corners; each report retains the observed support and line residual",
                              "Native RGB and depth are not assumed spatially aligned"], "messages": []}
    if len(depths) < MIN_FRAMES or len({marker["position"] for marker in markers}) < 2:
        report["messages"].append("At least three distinct frames and two visible deck positions are needed")
        return report
    world, pixel = np.asarray([p["world"] for p in points]), np.asarray([p["pixel"] for p in points])
    positions = np.asarray([p["card"] for p in points])
    try:
        pose = fit_factory_pose(world, pixel, geometry)
    except ValueError as exc:
        report["messages"].append(str(exc))
        return report
    report["pose"] = pose
    if pose["rms_px"] > MAX_HOLDOUT_RMS_PX:
        report["messages"].append("Marker pose fails the optical residual threshold; downstream measurements remain diagnostic")
    holdout_poses = {}
    for position in sorted(set(positions.tolist())):
        selected = positions == position
        result = {"position": position, "status": "unresolved", "passed": False}
        if len(set(positions[~selected])) < 2:
            result["reason"] = "fewer_than_two_other_positions"
        else:
            try:
                held_pose = fit_factory_pose(world[~selected], pixel[~selected], geometry)
                predicted, valid = _project(world[selected], held_pose, geometry)
                errors = np.linalg.norm(predicted - pixel[selected], axis=1)
                rms = float(np.sqrt(np.mean(errors ** 2)))
                passed = bool(valid.all() and rms <= MAX_HOLDOUT_RMS_PX and errors.max() <= 2 * MAX_HOLDOUT_RMS_PX)
                result.update(status="measured", passed=passed, rms_px=rms, max_px=float(errors.max()),
                              training_positions=sorted(set(positions[~selected].tolist())))
                holdout_poses[position] = held_pose
            except ValueError as exc:
                result["reason"] = str(exc)
        report["position_holdouts"].append(result)
    depth_stack = np.stack(depths)
    ray_grid, ray_valid = geometry.ray_grid()
    ray_valid.reshape(-1)[-160:] = False
    depth_stack[:, ~ray_valid] = 0
    finite_depth = np.where(depth_stack > 0, depth_stack, np.nan)
    # Only pixels observed in most temporal frames can support a plane.
    support = np.sum(depth_stack > 0, axis=0) >= max(MIN_FRAMES, math.ceil(.75 * len(depth_stack)))
    median_z = np.zeros(geometry.image_shape, dtype=float)
    median_z[support] = np.nanmedian(finite_depth[:, support], axis=0)
    for box in scene["boxes"]:
        position = box["location"]
        item = {"position": position, "status": "unresolved", "plane": None, "edges": [],
                "outline": {"status": "unresolved", "lengths": []}}
        mask = _surface_mask(box, pose, geometry) & support
        item["interior_pixels"] = int(mask.sum())
        if mask.sum() < 40:
            item["reason"] = "insufficient_visible_interior_depth"
            report["positions"].append(item)
            continue
        try:
            plane = fit_depth_plane(ray_grid[mask] * median_z[mask, None])
        except ValueError as exc:
            item["reason"] = str(exc)
            report["positions"].append(item)
            continue
        reference_pose = holdout_poses.get(position, pose)
        expected = _camera(_corners(box).mean(axis=0)[None], reference_pose)[0]
        normal = np.asarray(plane["normal_camera"])
        expected_normal = np.asarray(reference_pose["machine_to_camera"])[:, 2]
        if normal @ expected_normal < 0:
            normal = -normal
        plane["normal_camera"] = normal.tolist()
        plane_error = float((np.asarray(plane["center_camera_mm"]) - expected) @ normal)
        angle = float(np.degrees(np.arccos(np.clip(normal @ expected_normal, -1, 1))))
        # At oblique incidence, report the vertical deck-height equivalent in
        # addition to normal distance. Never call camera axial Z deck height.
        vertical_component = float(normal @ expected_normal)
        height_error = plane_error / vertical_component if abs(vertical_component) > .2 else None
        temporal = np.nanstd(finite_depth[:, mask], axis=0)
        ranges = median_z[mask] * np.linalg.norm(ray_grid[mask], axis=1)
        contours, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contour = max(contours, key=cv2.contourArea) if contours else np.empty((0, 1, 2), np.int32)
        boundary = cv2.approxPolyDP(contour, 1., True).reshape(-1, 2).tolist() if contour.size else []
        item.update(status="measured", plane=plane, normal_error_degrees=angle,
                    plane_normal_error_mm=plane_error, deck_height_error_mm=height_error,
                    reference_pose_held_out=position in holdout_poses,
                    median_axial_z_mm=float(np.median(median_z[mask])),
                    median_range_mm=float(np.median(ranges)),
                    range_percentiles_mm=np.percentile(ranges, [5, 50, 95]).tolist(),
                    fraction_below_specified_minimum_range=float(np.mean(ranges < get_mode(mode).min_distance_mm)),
                    specified_minimum_range_mm=get_mode(mode).min_distance_mm,
                    temporal_axial_std_median_mm=float(np.median(temporal)),
                    interior_mask_sha256=_hash(mask.tobytes()), interior_boundary_px=boundary,
                    reference_surface_identification="configured pad interior; independently fitted dominant measured plane")
        item["edges"] = _edge_observations(box, pose, geometry, plane, depth_stack, ray_grid)
        item["outline"] = _measure_outline(item["edges"], box, reference_pose)
        optical_holdout = next((held for held in report["position_holdouts"] if held["position"] == position), None)
        if item["outline"]["lengths"] and (optical_holdout is None or not optical_holdout["passed"]):
            # Reject the identification independently of whether its measured
            # length happens to agree with CAD. Keep the candidate as evidence;
            # do not hunt for a different boundary that fits the expected size.
            item["outline"]["candidate_lengths"] = item["outline"].pop("lengths")
            item["outline"]["lengths"] = []
            item["outline"]["status"] = "unresolved"
            item["outline"]["reason"] = ("position_registration_failed_independent_holdout_boundary_identity_ambiguous"
                                           if optical_holdout else "no_independent_marker_registration_for_position")
        report["positions"].append(item)
        for marker in [m for m in markers if m["position"] == position]:
            camera_points, valid = _plane_intersections(np.asarray(marker["corners"]), plane, geometry)
            marker_world = marker_points(marker, origins[str(position)])
            for index in np.flatnonzero(valid):
                report["marker_correspondences"].append({"marker_id": marker["id"], "position": position,
                    "corner_index": int(index), "depth_pixel_px": marker["corners"][index],
                    "world_mm": marker_world[index]["world"], "measured_camera_mm": camera_points[index].tolist(),
                    "measurement_source": "factory ray intersected with independently depth-fitted local top plane",
                    "temporal_frames": marker["temporal_frames"]})
    report["status"] = "limited"
    held_out_measured = [p for p in report["positions"] if p["status"] == "measured" and p["reference_pose_held_out"]]
    complete = [p for p in held_out_measured if p["outline"]["status"] == "measured"]
    if (len(complete) >= 2 and pose["rms_px"] <= MAX_HOLDOUT_RMS_PX
            and all(v["passed"] for v in report["position_holdouts"])
            and all(p["deck_height_error_mm"] is not None and abs(p["deck_height_error_mm"]) <= MAX_HEIGHT_ERROR_MM
                    for p in held_out_measured)
            and all(abs(edge["error_mm"]) <= 3. for p in complete for edge in p["outline"]["lengths"])):
        report["status"] = "validated"
    report["summary"] = {"visible_marker_positions": sorted(set(positions.tolist())),
                         "measured_planes": sum(p["status"] == "measured" for p in report["positions"]),
                         "complete_measured_outlines": len(complete),
                         "heldout_positions_passed": sum(v["passed"] for v in report["position_holdouts"]),
                         "accepted_physical_edges": sum(e["accepted"] for p in report["positions"] for e in p["edges"]),
                         "measured_edge_lengths": sum(len(p["outline"]["lengths"]) for p in report["positions"]),
                         "unresolved_candidate_lengths": sum(len(p["outline"].get("candidate_lengths", []))
                                                              for p in report["positions"])}
    report["summary"]["edge_measurements"] = [
        {"position": p["position"], **edge, "median_range_mm": p["median_range_mm"],
         "below_specified_minimum_range": p["median_range_mm"] < p["specified_minimum_range_mm"]}
        for p in report["positions"] for edge in p["outline"]["lengths"]]
    report["summary"]["failed_position_registration"] = [held["position"] for held in report["position_holdouts"] if not held["passed"]]
    report["summary"]["calibration_conclusion"] = (
        "Independent checks meet configured thresholds in observed regions" if report["status"] == "validated" else
        "Partial metric evidence only; failed registration, missing boundaries and near-range limitations remain unresolved")
    report["capture_metadata_sha256"] = _json_hash(metadatas)
    return report


def render_deck_review(amplitude: np.ndarray, report: dict, output_path: str | Path) -> None:
    """Save a compact evidence image; missing/failed measurements stay visible."""
    from PIL import Image, ImageDraw, ImageFont

    gray = amplitude_contrasts(amplitude)[0]
    base = cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
    tint = base.copy()
    for position in report["positions"]:
        boundary = np.asarray(position.get("interior_boundary_px", []), np.int32)
        if len(boundary) >= 3:
            cv2.fillPoly(tint, [boundary], (40, 160, 190))
    base = cv2.addWeighted(base, .82, tint, .18, 0)
    for position in report["positions"]:
        boundary = np.asarray(position.get("interior_boundary_px", []), np.int32)
        if len(boundary) >= 3:
            cv2.polylines(base, [boundary], True, (30, 180, 210), 1, cv2.LINE_AA)
            center = np.rint(boundary.mean(axis=0)).astype(int)
            cv2.putText(base, str(position["position"]), tuple(center), cv2.FONT_HERSHEY_SIMPLEX,
                        .6, (255, 255, 255), 2, cv2.LINE_AA)
        for edge in position["edges"]:
            if edge["accepted"]:
                observed = np.rint([sample["pixel_px"] for sample in edge["observations"]]).astype(np.int32)
                cv2.polylines(base, [observed], False, (65, 255, 130), 2, cv2.LINE_AA)
    canvas = Image.new("RGB", (1420, 890), (20, 25, 31))
    canvas.paste(Image.fromarray(base).resize((820, 820)), (20, 50))
    draw = ImageDraw.Draw(canvas)
    candidates = ("/System/Library/Fonts/SFNS.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    font_path = next((path for path in candidates if Path(path).is_file()), None)
    font = ImageFont.truetype(font_path, 18) if font_path else ImageFont.load_default(size=18)
    small = ImageFont.truetype(font_path, 16) if font_path else ImageFont.load_default(size=16)
    title = ImageFont.truetype(font_path, 24) if font_path else ImageFont.load_default(size=24)
    draw.text((20, 14), "Deck accuracy: observed depth against configured geometry", fill="white", font=title)
    x, y = 865, 58
    lines = [(f"Result: {report['status'].upper()}", (255, 205, 75)),
             (f"{report['frame_count']} distinct frames; factory optics fixed", "white"),
             ("Cyan: measured interior; green: depth edges", (100, 225, 230)),
             ("No dimensions or depth scale forced to fit", "white"), ("", "white"),
             ("Whole-position optical holdouts", "white")]
    for held in report["position_holdouts"]:
        text = (f"Pad {held['position']}: {held['rms_px']:.3f} px RMS  "
                f"{'PASS' if held['passed'] else 'FAIL'}") if "rms_px" in held else f"Pad {held['position']}: unresolved"
        lines.append((text, (145, 230, 180) if held["passed"] else (255, 155, 130)))
    lines += [("", "white"), ("Measured edges / configured length", "white")]
    for position in report["positions"]:
        for edge in position["outline"].get("candidate_lengths", []):
            lines.extend([(f"Pad {position['position']} {edge['side']}: unresolved candidate", (255, 155, 130)),
                          (f"  {edge['measured_mm']:.2f} / {edge['reference_mm']:.2f} mm; registration failed", (255, 155, 130))])
        for edge in position["outline"]["lengths"]:
            lines.extend([(f"Pad {position['position']} {edge['side']}: {edge['measured_mm']:.2f} / {edge['reference_mm']:.2f} mm", "white"),
                          (f"  Difference {edge['error_mm']:+.2f} mm ({edge['error_percent']:+.2f}%)",
                           (145, 230, 180) if abs(edge["error_mm"]) <= 3 else (255, 155, 130))])
    lines += [("", "white"), ("Pad    range     height error*    repeatability", "white")]
    for position in report["positions"]:
        if position["status"] == "measured":
            error = position.get("deck_height_error_mm")
            text = (f" {position['position']}      {position['median_range_mm']:.0f} mm    "
                    f"{error:+.2f} mm       {position['temporal_axial_std_median_mm']:.2f} mm") if error is not None else f" {position['position']}: height unresolved"
            lines.append((text, "white"))
    lines += [("", "white"), ("* Held out for pads with identified markers.", (195, 205, 215)),
              ("Repeatability is median temporal axial-Z SD.", (195, 205, 215)),
              ("Wide mode specified minimum range: 250 mm.", (255, 205, 75)),
              ("Near pads include measurements below that range.", (255, 205, 75)),
              ("Missing boundaries and failed checks stay unresolved.", (195, 205, 215))]
    for text, color in lines:
        draw.text((x, y), text, fill=color, font=small if len(text) > 47 else font)
        y += 26
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(destination)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", type=Path, help="Folder containing /snapshot.npz captures")
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--nvram", type=Path, required=True)
    parser.add_argument("--mode", choices=("nfov", "wfov-binned"), default="wfov-binned")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pattern", default="frame-*.npz", help="Snapshot filenames within the folder")
    parser.add_argument("--review", type=Path, help="Optional evidence image")
    args = parser.parse_args()
    frames = []
    for path in sorted(args.snapshots.glob(args.pattern)):
        with np.load(path, allow_pickle=False) as saved:
            frames.append(dict(saved))
    report = analyze_deck_snapshots(frames, args.profile, args.nvram, mode=args.mode)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    if args.review and frames:
        render_deck_review(np.median([frame["amplitude"] for frame in frames], axis=0).astype(np.uint16),
                           report, args.review)
    print(json.dumps({"status": report["status"], "report": str(args.output), **report.get("summary", {})}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
