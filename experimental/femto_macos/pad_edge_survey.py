#!/usr/bin/env python3
"""Survey visible pad boundaries in saved raw contrast images, offline.

The fixed camera/deck model identifies search strips only. Image gradients select
boundaries without a preference for zero displacement, and competing parallel
edges cause refusal. Neither the contrast nor model range is measured ToF depth.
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
from scipy.signal import find_peaks

from experimental.femto_macos.deck_reference import candidate_planes
from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    MAX_MANIFEST_BYTES,
    _CaptureReader,
    inspect_capture,
)

SEARCH_RADIUS_PX = 15.0
SEARCH_STEP_PX = 0.5
MIN_SCORE = 2.0
MIN_SUPPORT = 0.65
COMPETING_PEAK_RATIO = 0.6
MIN_TEMPORAL_FRAMES = 3
MIN_TEMPORAL_FRACTION = 0.75
MAX_JITTER_PX = 1.5


def _finite_array(value: Any, shape: tuple[int, ...], name: str) -> np.ndarray:
    result = np.asarray(value, dtype=float)
    if result.shape != shape or not np.all(np.isfinite(result)):
        raise ValueError(f"{name} must be finite with shape {shape}")
    return result


def _json_sha256(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _pad_boxes(scene: dict) -> list[dict]:
    boxes = scene.get("boxes")
    if not isinstance(boxes, list) or not 1 <= len(boxes) <= 100:
        raise ValueError("Scene must contain 1 to 100 geometry boxes")
    pads = [box for box in boxes if box.get("kind", "pad") == "pad"]
    if not pads:
        raise ValueError("Scene has no pad boxes")
    return pads


def project_valid_points(model: dict, world_mm: Any) -> tuple[np.ndarray, np.ndarray]:
    """Project individually valid rays; invalid pixels are NaN, never bridged."""
    world = np.asarray(world_mm, dtype=float)
    if world.ndim != 2 or world.shape[1] != 3 or not np.all(np.isfinite(world)):
        raise ValueError("world_mm must be a finite N by 3 array")
    rotation = _finite_array(model["machine_to_camera"], (3, 3), "machine_to_camera")
    translation = _finite_array(model["translation_mm"], (3,), "translation_mm")
    principal = _finite_array(model["principal_point_px"], (2,), "principal_point_px")
    focal = float(model["focal_px"])
    radial = float(model.get("radial_k", 0))
    scale = float(model.get("radial_scale_px", 320))
    if not all(math.isfinite(v) for v in (focal, radial, scale)) or min(focal, scale) <= 0:
        raise ValueError("Focal length and radial scale must be finite and positive")
    camera = world @ rotation.T + translation
    valid = camera[:, 2] > 0
    xy = np.zeros((len(world), 2))
    xy[valid] = camera[valid, :2] / camera[valid, 2:3] * focal / scale
    squared_radius = np.sum(xy * xy, axis=1)
    valid &= (1 + 3 * radial * squared_radius) > 0
    pixels = xy * (1 + radial * squared_radius[:, None]) * scale + principal
    valid &= np.all(np.isfinite(pixels), axis=1)
    pixels[~valid] = np.nan
    return pixels, valid


def _segments(points: np.ndarray, valid: np.ndarray) -> list[list[list[float]]]:
    """Separate contiguous visible sections; never join across missing rays."""
    runs: list[list[list[float]]] = []
    current: list[list[float]] = []
    for point, good in zip(points, valid):
        if good:
            current.append(point.tolist())
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def build_edge_priors(scene: dict, model: dict, width: int = 640,
                      height: int = 576) -> list[dict]:
    """Return finite search curves plus separately clipped display segments."""
    if width < 40 or height < 40:
        raise ValueError("Image is too small for a bounded 15-pixel edge search")
    boxes = _pad_boxes(scene)
    results = []
    for box in boxes:
        lower = _finite_array(box["lower_mm"], (3,), "lower_mm")
        upper = _finite_array(box["upper_mm"], (3,), "upper_mm")
        if np.any(upper <= lower):
            raise ValueError("Pad box upper bounds must exceed lower bounds")
        x0, y0, _ = lower
        x1, y1, z = upper
        corners = np.array([[x0, y0, z], [x1, y0, z], [x1, y1, z], [x0, y1, z]])
        position = int(box["location"])
        for side, first, last in zip(("back", "right", "front", "left"), corners,
                                     np.roll(corners, -1, axis=0)):
            t = np.linspace(0, 1, 61)
            world = first + t[:, None] * (last - first)
            pixels, valid = project_valid_points(model, world)
            # A centered derivative cannot cross an invalid projection boundary.
            tangent = np.full_like(pixels, np.nan)
            interior = valid[1:-1] & valid[:-2] & valid[2:]
            tangent[1:-1][interior] = (pixels[2:] - pixels[:-2])[interior]
            norm = np.linalg.norm(tangent, axis=1)
            normals = np.column_stack((-tangent[:, 1], tangent[:, 0]))
            np.divide(normals, norm[:, None], out=normals,
                      where=(np.isfinite(norm) & (norm > 0))[:, None])
            in_image = (valid & (pixels[:, 0] >= 0) & (pixels[:, 0] <= width - 1)
                        & (pixels[:, 1] >= 0) & (pixels[:, 1] <= height - 1))
            margin = SEARCH_RADIUS_PX + 2
            visible = (valid & np.isfinite(norm) & (norm > 0)
                       & (pixels[:, 0] > margin) & (pixels[:, 0] < width - margin)
                       & (pixels[:, 1] > margin) & (pixels[:, 1] < height - margin))
            visible[:5] = False
            visible[-5:] = False
            segments = _segments(pixels, in_image)
            visible_length = sum(float(np.linalg.norm(np.diff(np.asarray(run), axis=0), axis=1).sum())
                                 for run in _segments(pixels, visible) if len(run) > 1)
            results.append({
                "id": f"deck/{position}/{side}", "position": position, "side": side,
                "world_mm": world[visible], "model_pixels_px": pixels[visible],
                "normals_px": normals[visible], "t": t[visible],
                "visible_fraction": float(visible.sum() / 51),
                "visible_length_px": visible_length,
                "clipped": not bool(np.all(in_image)),
                "invalid_projection_fraction": float(1 - np.mean(valid)),
                "model_segments_px": segments,
                "canonical_length_mm": float(np.linalg.norm(last - first)),
            })
    return results


def detect_edge(image: np.ndarray, prior: dict) -> dict:
    """Select evidence in a broad normal strip; abstain on competing peaks."""
    gray = np.asarray(image, dtype=np.float32)
    if gray.ndim != 2 or gray.size > 4_000_000 or not np.all(np.isfinite(gray)):
        raise ValueError("image must be a finite bounded 2D grayscale image")
    if np.min(gray) < 0 or np.max(gray) > 255:
        raise ValueError("image must use the fixed 0 to 255 contrast scale")
    points = np.asarray(prior["model_pixels_px"], dtype=float)
    normals = np.asarray(prior["normals_px"], dtype=float)
    result: dict[str, Any] = {"accepted": False, "reasons": [], "candidates": [],
                              "offset_px": None, "support_fraction": 0.0,
                              "sample_offsets_px": [], "sample_supported": []}
    if len(points) < 15 or prior["visible_fraction"] < 0.4 or prior["visible_length_px"] < 20:
        result["reasons"].append("insufficient_visible_edge")
        return result
    if (points.shape != normals.shape or points.ndim != 2 or points.shape[1] != 2
            or not np.all(np.isfinite(points)) or not np.all(np.isfinite(normals))):
        raise ValueError("Search points and normals must be finite N by 2 arrays")
    if not np.allclose(np.linalg.norm(normals, axis=1), 1, atol=1e-5):
        raise ValueError("Search normals must be unit vectors")
    offsets = np.arange(-SEARCH_RADIUS_PX, SEARCH_RADIUS_PX + .01, SEARCH_STEP_PX)
    coords = points[:, None, :] + normals[:, None, :] * offsets[None, :, None]
    low, high = coords - normals[:, None, :], coords + normals[:, None, :]
    height, width = gray.shape
    for sample in (low, high):
        if (np.any(sample[..., 0] < 0) or np.any(sample[..., 0] > width - 1)
                or np.any(sample[..., 1] < 0) or np.any(sample[..., 1] > height - 1)):
            raise ValueError("Search strip leaves the image; use clipped edge priors")

    def remap(coordinates: np.ndarray) -> np.ndarray:
        return cv2.remap(gray, coordinates[..., 0].astype(np.float32),
                         coordinates[..., 1].astype(np.float32), cv2.INTER_LINEAR)

    gradient = np.abs(remap(high) - remap(low)) / 2
    threshold = np.maximum(1.5, gradient.max(axis=1) * .3)
    supported = gradient > threshold[:, None]
    support = supported.mean(axis=0)
    score = np.median(gradient, axis=0) * support
    peaks, _ = find_peaks(score, distance=6, prominence=.2)
    # Include maxima at the search limits so those cannot silently disappear.
    peaks = list(peaks)
    for boundary, neighbor in ((0, 1), (len(score) - 1, len(score) - 2)):
        if score[boundary] >= score[neighbor] and score[boundary] > .2:
            peaks.append(boundary)
    peaks = sorted(peaks, key=lambda i: -score[i])
    result["candidates"] = [{"offset_px": float(offsets[i]), "score": float(score[i]),
                              "support_fraction": float(support[i])} for i in peaks[:6]]
    if not peaks:
        result["reasons"].append("no_boundary_gradient")
        return result
    best = peaks[0]
    result.update(offset_px=float(offsets[best]), support_fraction=float(support[best]))
    if score[best] < MIN_SCORE:
        result["reasons"].append("weak_boundary_gradient")
    if support[best] < MIN_SUPPORT:
        result["reasons"].append("insufficient_continuous_support")
    if abs(offsets[best]) >= SEARCH_RADIUS_PX - 2:
        result["reasons"].append("peak_at_search_boundary")
    competing = [i for i in peaks[1:] if abs(offsets[i] - offsets[best]) >= 3
                 and score[i] >= COMPETING_PEAK_RATIO * score[best]]
    if competing:
        result["reasons"].append("ambiguous_parallel_boundaries")
    # Refine individual observations only within the selected peak's basin.
    local = np.flatnonzero(np.abs(offsets - offsets[best]) <= 1)
    selected = local[np.argmax(gradient[:, local], axis=1)]
    result["sample_offsets_px"] = offsets[selected].tolist()
    result["sample_supported"] = supported[np.arange(len(points)), selected].tolist()
    result["accepted"] = not result["reasons"]
    return result


def survey_frames(images: Any, scene: dict, model: dict,
                  frame_ids: list[str] | None = None) -> dict:
    """Survey distinct temporal frames; raw slices/contrast variants are not votes.

    When IDs are omitted, image hashes identify repeated input. Raw capture users
    pass payload hashes, because independent frames may have identical contrast.
    Caller-supplied IDs must identify source frames, never processing variants.
    """
    frames = list(images)
    if not 1 <= len(frames) <= 120:
        raise ValueError("Expected 1 to 120 contrast frames")
    shapes = {np.asarray(frame).shape for frame in frames}
    if len(shapes) != 1 or len(next(iter(shapes))) != 2:
        raise ValueError("All contrast frames must share one 2D shape")
    height, width = next(iter(shapes))
    if height * width > 4_000_000:
        raise ValueError("Contrast frames exceed the bounded image size")
    ids = frame_ids if frame_ids is not None else [
        hashlib.sha256(np.ascontiguousarray(frame).tobytes()).hexdigest() for frame in frames]
    if len(ids) != len(frames) or any(not isinstance(item, str) or not item for item in ids):
        raise ValueError("frame_ids must contain one nonempty source identity per frame")
    distinct = list(dict.fromkeys(ids))
    indices = [ids.index(identifier) for identifier in distinct]
    priors = build_edge_priors(scene, model, width, height)
    detections: list[list[dict]] = []
    for index in indices:
        image = np.asarray(frames[index], dtype=np.float32)
        # The same mild filter is used for all real and synthetic observations.
        image = cv2.GaussianBlur(image, (5, 5), .8)
        detections.append([detect_edge(image, prior) for prior in priors])
    count = len(indices)
    needed = max(MIN_TEMPORAL_FRAMES, math.ceil(MIN_TEMPORAL_FRACTION * count))
    edges = []
    for i, prior in enumerate(priors):
        results = [frame[i] for frame in detections]
        accepted = [result for result in results if result["accepted"]]
        reasons = sorted({reason for result in results for reason in result["reasons"]})
        offsets = np.array([result["offset_px"] for result in accepted])
        median = float(np.median(offsets)) if len(offsets) else None
        jitter = float(np.std(offsets)) if len(offsets) else None
        ok = len(accepted) >= needed and jitter is not None and jitter <= MAX_JITTER_PX
        if len(accepted) < needed:
            reasons.append("insufficient_distinct_temporal_support")
        if jitter is not None and jitter > MAX_JITTER_PX:
            reasons.append("temporal_boundary_jitter")
        observations = []
        if ok:
            sample_offsets = np.array([result["sample_offsets_px"] for result in accepted])
            sample_support = np.array([result["sample_supported"] for result in accepted])
            for j in range(len(prior["world_mm"])):
                used = sample_offsets[sample_support[:, j], j]
                if len(used) < needed:
                    continue
                offset = float(np.median(used))
                temporal_jitter = float(np.std(used))
                sigma = max(.5, temporal_jitter)
                point = prior["model_pixels_px"][j] + prior["normals_px"][j] * offset
                observations.append({
                    "world_mm": prior["world_mm"][j].tolist(), "pixel_px": point.tolist(),
                    "normal_px": prior["normals_px"][j].tolist(), "edge_id": prior["id"],
                    "sigma_px": sigma, "t": float(prior["t"][j]),
                    "temporal_jitter_px": temporal_jitter,
                    "offset_px": offset, "temporal_support_frames": len(used),
                })
            if len(observations) < 10:
                ok = False
                reasons.append("insufficient_repeatable_sample_positions")
                observations = []
        edge = {key: prior[key] for key in ("id", "position", "side", "visible_fraction",
                "visible_length_px", "clipped", "invalid_projection_fraction",
                "model_segments_px", "canonical_length_mm")}
        edge.update(accepted=ok, reasons=[] if ok else sorted(set(reasons)),
                    frame_rejection_reasons=sorted({reason for result in results
                                                   for reason in result["reasons"]}),
                    ambiguous=any("ambiguous_parallel_boundaries" in result["reasons"]
                                  for result in results),
                    offset_px=median if ok else None, jitter_px=jitter,
                    support_fraction=float(np.median([r["support_fraction"] for r in results])),
                    accepted_frames=len(accepted), distinct_frames=count,
                    observations=observations,
                    sample_temporal_jitter_rms_px=(float(np.sqrt(np.mean([
                        sample["temporal_jitter_px"] ** 2 for sample in observations])))
                        if observations else None),
                    measured_pixels_px=[sample["pixel_px"] for sample in observations],
                    frame_results=results)
        edges.append(edge)
    rotation = np.asarray(model["machine_to_camera"])
    translation = np.asarray(model["translation_mm"])
    pads = []
    for box in _pad_boxes(scene):
        lower, upper = np.array(box["lower_mm"]), np.array(box["upper_mm"])
        center = (lower + upper) / 2
        center[2] = upper[2]
        camera = rotation @ center + translation
        pad_edges = [edge for edge in edges if edge["position"] == int(box["location"])]
        accepted_edges = [edge for edge in pad_edges if edge["accepted"]]
        pads.append({
            "position": int(box["location"]), "model_center_world_mm": center.tolist(),
            "model_range_mm": float(np.linalg.norm(camera)),
            "model_range_kind": "canonical model with fixed fitted optics; not measured depth",
            "accepted_edge_ids": [edge["id"] for edge in accepted_edges],
            "boundary_supported": bool(accepted_edges),
            "full_outline_observed": False,
            "all_four_edge_directions_supported": len(accepted_edges) == 4,
            "outline_note": "Central edge samples only; corners/endpoints are excluded and no complete observed polygon is reconstructed.",
            "model_projected_edge_segments_px": {e["side"]: e["model_segments_px"] for e in pad_edges},
            "observations": [sample for edge in accepted_edges for sample in edge["observations"]],
            "accepted_edge_offset_rms_px": (float(np.sqrt(np.mean([e["offset_px"] ** 2
                                                                  for e in accepted_edges])))
                                             if accepted_edges else None),
            "edge_fit_training_position": int(box["location"]) in {2, 5},
        })
    return {
        "schema_version": 1, "data_kind": "RAW_CONTRAST_EDGE_SURVEY_NOT_DEPTH",
        "calibrated_depth_available": False, "camera_model_refit": False,
        "input_frame_count": len(frames), "distinct_frame_count": count,
        "duplicate_frame_count": len(frames) - count, "frame_ids": distinct,
        "provenance": {"scene_sha256": _json_sha256(scene), "model_sha256": _json_sha256(model)},
        "image_size_px": [width, height], "pads": pads, "edges": edges,
        "method": {
            "contrast": "mean of low ten codeword bits across nine candidate planes, fixed scale 0..255",
            "search_radius_px": SEARCH_RADIUS_PX, "search_step_px": SEARCH_STEP_PX,
            "minimum_peak_score": MIN_SCORE, "minimum_support_fraction": MIN_SUPPORT,
            "competing_peak_ratio": COMPETING_PEAK_RATIO,
            "minimum_distinct_frames": MIN_TEMPORAL_FRAMES,
            "minimum_temporal_fraction": MIN_TEMPORAL_FRACTION,
            "maximum_temporal_offset_std_px": MAX_JITTER_PX,
            "range_note": "Model ranges and pixel discrepancies do not measure depth-sensor accuracy.",
            "occlusion_note": "Missing/ambiguous boundaries are unresolved; occlusion and weak contrast cannot be separated automatically.",
            "sample_note": "Samples on one edge are correlated; sample count is not independent replication.",
            "precision_note": "Offset search is quantized to half a native pixel; zero reported peak jitter is not zero localization uncertainty. Sample sigma has a half-pixel floor and excludes optical-model/material-identity error.",
            "material_boundary_note": "Gradient support does not distinguish a label-card boundary from a closely neighboring molded rim; sub-three-pixel alternatives can remain unresolved.",
            "training_note": "Camera optics include marker evidence and original pad-2/pad-5 edges. Other pad edges were not fitted here.",
        },
    }


def analyze_capture(capture_dir: str | Path, scene: dict, model: dict) -> dict:
    """Verify bounded saved files before extracting one contrast per raw frame."""
    integrity = inspect_capture(capture_dir)
    if not integrity["file_integrity_verified"] or integrity.get("capture_kind") != "raw_transport":
        raise ValueError("Survey requires a verified raw_transport capture")
    images, ids = [], []
    reader = _CaptureReader(Path(capture_dir))
    try:
        manifest_bytes = reader.read("manifest.json", MAX_MANIFEST_BYTES)
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        for frame in integrity["frames"]:
            entry = frame["integrity"]
            payload = reader.read(frame["file"], MAX_FRAME_BYTES, entry["bytes"])
            digest = hashlib.sha256(payload).hexdigest()
            if digest != entry["sha256"]:
                raise ValueError("Capture changed after verification")
            planes = candidate_planes(payload)
            images.append(np.mean(planes & 1023, axis=0).astype(np.float32) * (255 / 1023))
            ids.append(digest)
        if reader.read("manifest.json", MAX_MANIFEST_BYTES) != manifest_bytes:
            raise ValueError("Manifest changed during survey")
    finally:
        reader.close()
    report = survey_frames(images, scene, model, ids)
    report["provenance"]["manifest_sha256"] = manifest_hash
    report.update(capture_directory=str(Path(capture_dir).resolve()),
                  file_integrity_verified=True, source_capture_complete=integrity["source_capture_complete"],
                  observed_first_header_counters=integrity["sensor_counters"])
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--scene", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    scene = json.loads(args.scene.read_text())
    scene = scene.get("scene", scene)
    model = json.loads(args.model.read_text())
    model = model.get("combined", model).get("model", model)
    report = analyze_capture(args.capture, scene, model)
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps({"output": str(args.output), "distinct_frames": report["distinct_frame_count"],
                      "supported_positions": [p["position"] for p in report["pads"] if p["boundary_supported"]]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
