"""Automatically align visible printed cards in a verified, offline Bolt capture.

The two fixed display contrasts are experimental views of sensor codewords,
not decoded phase samples. A planar image fit never supplies calibrated depth,
factory camera intrinsics, a motion target, or a production calibration write.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import yaml
from scipy.optimize import least_squares

from experimental.femto_macos.deck_reference import candidate_planes, canonical_deck_scene
from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    MAX_MANIFEST_BYTES,
    _CaptureReader,
    inspect_capture,
)
from pybravo.profile.profile import BravoProfile
from pybravo.vision import deck_cards
from pybravo.vision.card_reader import marker_points, read_markers
from pybravo.web.vision_scene import card_origins

CONSENSUS_PX = 3.0
FIT_RMS_PX = 3.0
HELD_OUT_MAX_PX = 6.0
MIN_FRAMES = 3
CONTRASTS = ("raw11_linear", "low10_linear")
RADIAL_BOUNDS = (-0.15, 0.4)
RADIAL_STARTS = (-0.1, 0.0, 0.1, 0.25)
IMAGE_CENTER = (320.0, 288.0)
IMAGE_SCALE = 320.0


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _quad(value: Any) -> np.ndarray:
    result = np.asarray(value, dtype=float)
    if result.shape != (4, 2) or not np.isfinite(result).all():
        raise ValueError("Marker corners must be four finite XY points")
    return result


def aggregate_markers(observations: list[dict], verified_frame_count: int) -> list[dict]:
    """Give every distinct frame one vote, regardless of slices or contrasts.

    The caller must remove repeated payload hashes before supplying observations.
    ``verified_frame_count`` is the count of distinct verified payloads, including
    frames in which no marker was found. Repeated views are not independent data.
    """
    if type(verified_frame_count) is not int or verified_frame_count < 1:
        raise ValueError("A positive distinct verified frame count is required")
    groups: dict[int, list[dict]] = defaultdict(list)
    for observation in observations:
        groups[int(observation["id"])].append(observation)
    required_frames = max(MIN_FRAMES, math.ceil(verified_frame_count / 2))
    result = []
    for marker_id, readings in sorted(groups.items()):
        decoded = deck_cards.decode_marker_id(marker_id)
        position, role = decoded if decoded is not None else (None, "unknown")
        reasons = []
        if decoded is None:
            reasons.append("Marker ID is not in the printed card layout")
        elif role.startswith("standing"):
            reasons.append("Standing marker has no known planar position")
        if any(item.get("position") != position or item.get("role") != role for item in readings):
            reasons.append("Marker identity conflicts with the canonical printed layout")
        by_frame: dict[int, list[dict]] = defaultdict(list)
        for item in readings:
            by_frame[int(item["frame_index"])].append(item)
        frame_quads, frame_indices, rejected_frames = [], [], []
        max_within = 0.0
        for frame_index, frame_readings in sorted(by_frame.items()):
            try:
                quads = np.stack([_quad(item["corners"]) for item in frame_readings])
                median = np.median(quads, axis=0)
                distance = float(np.linalg.norm(quads - median, axis=2).max())
                max_within = max(max_within, distance)
                if distance > CONSENSUS_PX:
                    raise ValueError("Conflicting same-ID corners across slices/contrasts (possible duplicate marker)")
                # A repeated ID within one detector view is an ambiguity even
                # when both detections happen to have similar corners.
                view_keys = [(item.get("variant"), item.get("slice")) for item in frame_readings]
                if len(view_keys) != len(set(view_keys)):
                    raise ValueError("Duplicate marker ID in one detector view")
                frame_quads.append(median)
                frame_indices.append(frame_index)
            except (TypeError, ValueError) as exc:
                rejected_frames.append({"frame_index": frame_index, "reason": str(exc)})
        corners, temporal_jitter = None, None
        if frame_quads:
            medians = np.stack(frame_quads)
            center = np.median(medians, axis=0)
            corners = center.tolist()
            temporal_jitter = float(np.linalg.norm(medians - center, axis=2).max())
            if temporal_jitter > CONSENSUS_PX:
                reasons.append("Marker corners move more than 3 px across distinct frames")
        if len(frame_indices) < required_frames:
            reasons.append(f"Needs {required_frames} distinct frames; found {len(frame_indices)} agreeing frames")
        result.append({
            "id": marker_id, "position": position, "role": role,
            "corners_px": corners, "frames_used": len(frame_indices), "frame_indices": frame_indices,
            "required_frames": required_frames, "observations": len(readings),
            "detector_mirror_flags": sorted({bool(item.get("mirrored", False)) for item in readings}),
            "jitter_px": temporal_jitter, "within_frame_max_jitter_px": max_within,
            "rejected_frames": rejected_frames, "accepted": not reasons,
            "reasons": reasons, "fit_error_px": None,
        })
    return result


def _project(matrix: np.ndarray, world: np.ndarray) -> np.ndarray:
    homogeneous = np.column_stack((world, np.ones(len(world)))) @ matrix.T
    if not np.isfinite(homogeneous).all() or np.any(np.abs(homogeneous[:, 2]) < 1e-10):
        raise ValueError("Homography places a point at an undefined projective horizon")
    pixels = homogeneous[:, :2] / homogeneous[:, 2, None]
    if not np.isfinite(pixels).all():
        raise ValueError("Homography produced non-finite pixels")
    return pixels


def _homography(world: np.ndarray, pixels: np.ndarray) -> np.ndarray:
    if not np.isfinite(world).all() or not np.isfinite(pixels).all():
        raise ValueError("Homography coordinates must be finite")
    if len(world) < 4 or np.linalg.matrix_rank(np.column_stack((world, np.ones(len(world))))) < 3:
        raise ValueError("World points do not span a plane")
    if np.linalg.matrix_rank(np.column_stack((pixels, np.ones(len(pixels))))) < 3:
        raise ValueError("Image points are collinear")
    matrix, _ = cv2.findHomography(world.astype(np.float64), pixels.astype(np.float64), method=0)
    if matrix is None or not np.isfinite(matrix).all() or np.linalg.matrix_rank(matrix) != 3:
        raise ValueError("No finite, nonsingular planar homography could be fitted")
    _project(matrix, world)
    return matrix


def _hull(points: np.ndarray) -> list:
    return cv2.convexHull(points.astype(np.float32)).reshape(-1, 2).astype(float).tolist()


def _predict_model(model: dict, world: np.ndarray) -> np.ndarray:
    """Project only where the forward radial map is finite and monotonic."""
    matrix = np.asarray(model["homography"])
    rays = np.column_stack((world, np.ones(len(world)))) @ matrix.T
    sign = model.get("denominator_sign", 1.0)
    if np.any(rays[:, 2] * sign <= 1e-10):
        raise ValueError("Projection crosses the model's projective horizon")
    pixels = _project(matrix, world)
    if model["name"] == "homography":
        return pixels
    uv = (pixels - np.asarray(model["center"])) / model["scale"]
    radius2 = np.sum(uv ** 2, axis=1)
    if np.any(1.0 + 3.0 * model["k"] * radius2 <= 0):
        raise ValueError("Projection leaves the monotonic radial domain")
    projected = uv * (1.0 + model["k"] * radius2[:, None]) * model["scale"] + np.asarray(model["center"])
    if not np.isfinite(projected).all():
        raise ValueError("Radial projection produced non-finite pixels")
    return projected


def _model_errors(model: dict, world: np.ndarray, pixels: np.ndarray) -> dict:
    distance = np.linalg.norm(_predict_model(model, world) - pixels, axis=1)
    return {"rms_px": float(np.sqrt(np.mean(distance ** 2))), "max_px": float(distance.max())}


def _fit_model(world: np.ndarray, pixels: np.ndarray, radial: bool) -> dict:
    matrix = _homography(world, pixels)
    sign = float(np.sign((np.column_stack((world, np.ones(len(world)))) @ matrix.T)[0, 2]))
    model = {"name": "homography", "homography": matrix.tolist(), "k": 0.0,
             "center": list(IMAGE_CENTER), "scale": IMAGE_SCALE, "denominator_sign": sign}
    if not radial:
        _predict_model(model, world)
        return model
    # World normalization is only numerical conditioning. The exported H maps
    # world XY directly to undistorted pixels; no hidden normalization is needed.
    mean, scale = world.mean(axis=0), world.std(axis=0)
    if np.any(scale <= 1e-10):
        raise ValueError("Radial fit needs points spanning both world axes")
    normalized = (world - mean) / scale
    design = np.column_stack((normalized, np.ones(len(world))))
    observed = (pixels - np.asarray(IMAGE_CENTER)) / IMAGE_SCALE
    initial_h = _homography(normalized, observed)
    if abs(initial_h[2, 2]) < 1e-10:
        raise ValueError("Cannot normalize radial-fit homography")
    initial = (initial_h / initial_h[2, 2]).ravel()[:8]

    def residual(parameters: np.ndarray) -> np.ndarray:
        rays = design @ np.r_[parameters[:8], 1.0].reshape(3, 3).T
        denominator = rays[:, 2:3]
        # Finite penalty lets the optimizer leave an invalid trial without ever
        # accepting a horizon crossing as usable geometry.
        if np.any(np.abs(denominator) < 1e-10):
            return np.full(len(world) * 2, 1e12)
        uv = rays[:, :2] / denominator
        predicted = uv * (1.0 + parameters[8] * np.sum(uv ** 2, axis=1, keepdims=True))
        return np.nan_to_num((predicted - observed).ravel() * IMAGE_SCALE, nan=1e12, posinf=1e12, neginf=-1e12)

    trials = []
    for initial_k in RADIAL_STARTS:
        fit = least_squares(residual, np.r_[initial, initial_k],
                            bounds=(np.r_[np.full(8, -np.inf), RADIAL_BOUNDS[0]],
                                    np.r_[np.full(8, np.inf), RADIAL_BOUNDS[1]]),
                            max_nfev=1500, ftol=1e-11, xtol=1e-11, gtol=1e-10)
        if not fit.success or not np.isfinite(fit.x).all():
            continue
        transform = np.array([[1 / scale[0], 0, -mean[0] / scale[0]],
                              [0, 1 / scale[1], -mean[1] / scale[1]], [0, 0, 1]])
        camera = np.array([[IMAGE_SCALE, 0, IMAGE_CENTER[0]], [0, IMAGE_SCALE, IMAGE_CENTER[1]], [0, 0, 1]])
        exported_h = camera @ np.r_[fit.x[:8], 1.0].reshape(3, 3) @ transform
        sign = float(np.sign((design @ np.r_[fit.x[:8], 1.0].reshape(3, 3).T)[0, 2]))
        candidate = {"name": "homography_plus_one_radial", "homography": exported_h.tolist(),
                     "k": float(fit.x[8]), "center": list(IMAGE_CENTER), "scale": IMAGE_SCALE,
                     "denominator_sign": sign, "k_bounds": list(RADIAL_BOUNDS),
                     "k_at_bound": bool(min(abs(fit.x[8] - bound) for bound in RADIAL_BOUNDS) < 1e-5),
                     "optimizer_evaluations": int(fit.nfev), "optimizer_success": True}
        try:
            error = _model_errors(candidate, world, pixels)
        except ValueError:
            continue
        trials.append((error["rms_px"], candidate))
    if not trials:
        raise ValueError("No converged monotonic radial fit was available")
    best = min(trials, key=lambda trial: trial[0])[1]
    undistorted = (_project(np.asarray(best["homography"]), world) - np.asarray(IMAGE_CENTER)) / IMAGE_SCALE
    radius2 = np.sum(undistorted ** 2, axis=1)
    best["max_training_undistorted_radius"] = float(np.sqrt(radius2.max()))
    best["minimum_training_radial_derivative"] = float((1 + 3 * best["k"] * radius2).min())
    best["homography_maps"] = "World XY millimetres to undistorted pixels, before the one-term radial map"
    best["fixed_center_is_factory_intrinsics"] = False
    return best


def _validate_model(world: np.ndarray, pixels: np.ndarray, ids: np.ndarray, radial: bool) -> dict:
    model = _fit_model(world, pixels, radial)
    fit = _model_errors(model, world, pixels)
    held_out_results = []
    for marker_id in sorted(set(ids.tolist())):
        selected = ids == marker_id
        held_out = {"marker": marker_id, "rms_px": None, "max_px": None, "passed": False}
        try:
            other = _fit_model(world[~selected], pixels[~selected], radial)
            held_out.update(_model_errors(other, world[selected], pixels[selected]))
            held_out["model_k"] = other["k"]
            held_out["passed"] = held_out["rms_px"] <= FIT_RMS_PX and held_out["max_px"] <= HELD_OUT_MAX_PX
        except (ValueError, cv2.error) as exc:
            held_out["reason"] = str(exc)
        held_out_results.append(held_out)
    return {"model": model, "fit": fit, "validation": {
        "method": "leave_one_marker_out_diagnostic", "results": held_out_results,
        "passed": fit["rms_px"] <= FIT_RMS_PX and all(item["passed"] for item in held_out_results),
        "thresholds": {"training_rms_px": FIT_RMS_PX, "held_out_rms_px": FIT_RMS_PX,
                       "held_out_max_px": HELD_OUT_MAX_PX}, "independent_physical_validation": False}}


def fit_alignment(markers: list[dict], origins: dict[int, Any]) -> dict:
    """Fit every accepted marker; withhold each whole marker for diagnostics.

    No robust selection discards a difficult marker to improve the score. The
    validation is internal image consistency, not independent physical truth.
    """
    result: dict[str, Any] = {
        "points": [], "homography": None, "fit": {"rms_px": None, "max_px": None},
        "validation": {"method": "leave_one_marker_out_diagnostic", "results": [], "passed": False,
                       "thresholds": {"training_rms_px": FIT_RMS_PX, "held_out_rms_px": FIT_RMS_PX,
                                      "held_out_max_px": HELD_OUT_MAX_PX},
                       "independent_physical_validation": False},
        "support": {"world_xy_hull": [], "image_xy_hull": []}, "card_outlines": [],
        "projected_cards": [], "model": None, "baseline": None, "radial_candidate": None, "messages": [],
    }
    accepted = [marker for marker in markers if marker.get("accepted")]
    if len({marker["id"] for marker in accepted}) != len(accepted):
        result["messages"].append("Duplicate accepted marker IDs cannot define independent marker evidence")
        return result
    if len(accepted) < 3:
        result["messages"].append("At least three stable flat markers are needed; full-deck visibility is not required.")
        return result
    points = []
    try:
        for marker in accepted:
            identity = deck_cards.decode_marker_id(marker["id"])
            if identity != (marker["position"], marker["role"]) or marker["role"].startswith("standing"):
                raise ValueError("Accepted markers must match a flat canonical printed marker")
            item = {**marker, "corners": _quad(marker["corners_px"]).tolist()}
            points.extend(marker_points(item, origins[marker["position"]]))
        world = np.asarray([point["world"][:2] for point in points], dtype=float)
        pixels = np.asarray([point["pixel"] for point in points], dtype=float)
        ids = np.asarray([point["marker"] for point in points])
        baseline = _validate_model(world, pixels, ids, radial=False)
    except (KeyError, TypeError, ValueError, cv2.error) as exc:
        result["messages"].append(f"Planar fit unavailable: {exc}")
        return result
    result["points"] = points
    result["baseline"] = baseline
    selected_model = baseline
    try:
        radial_candidate = _validate_model(world, pixels, ids, radial=True)
        result["radial_candidate"] = radial_candidate
        # Predeclared training objective only. Held-out errors never select a
        # model, its bounds, its contrast views, or its numerical start.
        if radial_candidate["fit"]["rms_px"] + 1e-9 < baseline["fit"]["rms_px"]:
            selected_model = radial_candidate
    except (ValueError, cv2.error) as exc:
        result["messages"].append(f"Bounded radial candidate unavailable: {exc}")
    result.update(selected_model)
    model = selected_model["model"]
    result["homography"] = model["homography"]
    result["support"] = {"world_xy_hull": _hull(world), "image_xy_hull": _hull(pixels),
                         "meaning": "Convex hull of measured corners; predictions outside it are extrapolations"}
    for marker in accepted:
        selected = ids == marker["id"]
        marker["fit_error_px"] = _model_errors(model, world[selected], pixels[selected])
    for position in sorted({marker["position"] for marker in accepted}):
        layout = deck_cards.card_layout(position)
        ox, oy, oz = origins[position]
        width, height = layout["width_mm"], layout["height_mm"]
        outline = np.asarray([[ox, oy], [ox + width, oy], [ox + width, oy + height], [ox, oy + height]])
        try:
            sampled = np.concatenate([np.linspace(outline[index], outline[(index + 1) % 4], 17, endpoint=False)
                                      for index in range(4)] + [outline[:1]])
            projected = _predict_model(model, sampled).tolist()
            result["projected_cards"].append({"position": position, "pixels": projected, "measured": False})
            result["card_outlines"].append({
                "position": position, "world": [[float(x), float(y), float(oz)] for x, y in outline],
                "corners_px": _predict_model(model, outline).tolist(), "measured": False,
                "kind": "projected_canonical_card_outline", "may_extend_beyond_measured_support": True,
            })
        except ValueError:
            result["messages"].append(f"Card {position} outline crosses an undefined projection and was omitted")
    return result


def analyze_capture(capture_dir: str | Path, profile_path: str | Path) -> dict:
    """Analyze verified saved bytes only; never open a camera or save calibration."""
    directory = Path(capture_dir).resolve(strict=True)
    scene = canonical_deck_scene(profile_path)
    profile_bytes = Path(profile_path).read_bytes()
    if _hash(profile_bytes) != scene["profile_sha256"]:
        raise ValueError("Profile changed while constructing canonical geometry")
    profile = BravoProfile._from_dict(yaml.safe_load(profile_bytes))
    model = SimpleNamespace(profile=profile, _teachpoints=profile.teachpoints, _deck=None)
    origin_description = card_origins(model, thickness_mm=0.0)
    origins = {int(position): origin for position, origin in origin_description["cards"].items()}
    reader = _CaptureReader(directory)
    observations, hashes, frames, messages = [], set(), [], []
    try:
        original_manifest = reader.read("manifest.json", MAX_MANIFEST_BYTES)
        verification = inspect_capture(directory)
        if not verification["file_integrity_verified"]:
            raise ValueError("Capture verification failed: " + "; ".join(verification["errors"]))
        manifest = json.loads(original_manifest)
        if manifest["capture_kind"] != "raw_transport":
            raise ValueError("Automatic card alignment requires raw image transport, not firmware data")
        device = manifest.get("device", {})
        if (device.get("vendor_id"), device.get("product_id"), device.get("interface")) != (0x2BC5, 0x066B, 2):
            raise ValueError("Capture identity is not a Femto Bolt depth transport")
        for index, frame in enumerate(manifest["frames"]):
            payload = reader.read(frame["file"], MAX_FRAME_BYTES, frame["bytes"])
            digest = _hash(payload)
            if digest != frame["sha256"].lower():
                raise ValueError(f"Frame {index} changed after verification")
            entry = {"index": index, "file": frame["file"], "sha256": digest,
                     "repeated_payload": digest in hashes, "used": False}
            frames.append(entry)
            if digest in hashes:
                continue
            hashes.add(digest)
            try:
                planes = candidate_planes(payload)
            except ValueError as exc:
                entry["reason"] = str(exc)
                continue
            entry["used"] = True
            for variant in CONTRASTS:
                maximum = 2047 if variant == "raw11_linear" else 1023
                for slice_index, plane in enumerate(planes):
                    codes = plane if variant == "raw11_linear" else np.bitwise_and(plane, 1023)
                    grey = np.rint(np.clip(codes, 0, maximum).astype(np.float32) * (255.0 / maximum)).astype(np.uint8)
                    detected = read_markers(grey)
                    for marker in detected["markers"]:
                        observations.append({**marker, "frame_index": index, "slice": slice_index,
                                             "variant": variant, "mirrored": detected.get("mirrored", False)})
            # Only one payload/plane stack is retained; marker evidence is small.
            del planes
        if reader.read("manifest.json", MAX_MANIFEST_BYTES) != original_manifest:
            raise ValueError("Capture manifest changed during automatic alignment")
    finally:
        reader.close()
    if not hashes:
        raise ValueError("No verified frame evidence is available")
    markers = aggregate_markers(observations, len(hashes))
    alignment = fit_alignment(markers, origins)
    if alignment["homography"] is None:
        status = "insufficient_evidence"
    elif alignment["validation"]["passed"]:
        status = "estimated"
    else:
        status = "limited"
        messages.append("The candidate fit failed held-out marker checks; retain it for review, not physical validation.")
    if not manifest["complete"]:
        messages.append("The source capture was incomplete; only its saved verified frames were analyzed.")
    messages.extend(alignment.pop("messages"))
    layouts = [deck_cards.card_layout(position) for position in deck_cards.POSITIONS]
    used_frames = sorted({index for marker in markers if marker["accepted"] for index in marker["frame_indices"]})
    return {
        "schema_version": 1, "kind": "experimental_femto_planar_card_alignment", "status": status,
        "local_validation_passed": alignment["validation"]["passed"], "markers": markers,
        "frame_count": len(frames), "frames_used": len(used_frames),
        **alignment, "messages": messages, "file_integrity_verified": True,
        "depth_available": False, "calibrated_depth_available": False, "phase_samples_decoded": False,
        "payload_structure_validated": False, "production_calibration_written": False,
        "provenance": {
            "capture_directory": str(directory), "manifest_sha256": _hash(original_manifest),
            "frames": frames, "verified_frames": len(frames), "distinct_verified_frames": len(hashes),
            "frame_count": len(frames), "frames_used": len(used_frames), "used_frame_indices": used_frames,
            "analyzed_frames": sum(frame["used"] for frame in frames),
            "sdk_revision": manifest.get("sdk_revision"), "transport_patch": manifest.get("transport_patch"),
            "device": manifest.get("device"), "transport_profile": manifest.get("profile"),
            "profile_sha256": scene["profile_sha256"], "scene_sha256": scene["sha256"],
            "profile_source": scene["source"], "card_origins": origin_description,
            "card_layout_sha256": _hash(_json(layouts).encode()), "card_layout_source": "pybravo.vision.deck_cards",
            "card_dictionary": deck_cards.DICTIONARY, "preview_width": 640, "preview_height": 576,
            "contrasts": list(CONTRASTS), "slices_per_frame": 9,
            "model_selection": "Lowest training RMS only; no held-out score selects models or parameters",
            "radial_model": {"center_px": list(IMAGE_CENTER), "scale_px": IMAGE_SCALE,
                             "k_bounds": list(RADIAL_BOUNDS), "initial_k_values": list(RADIAL_STARTS),
                             "formula": "normalized_distorted = normalized_undistorted * (1 + k * radius_squared)",
                             "factory_intrinsics_known": False},
            "raw11_mapping": "Clip unsigned codewords to 0..2047, then linearly map to 0..255",
            "low10_mapping": "Keep low 10 codeword bits, then linearly map 0..1023 to 0..255; experimental contrast only",
            "assumptions": ["Printed cards lie flat and unturned on their taught pads", "Card thickness is assumed 0 mm",
                            "The current profile describes the captured deck; this has not been independently confirmed",
                            "Alignment uses world XY only; card heights and 3D camera geometry are not solved",
                            "The fixed-center radial term is an image-fitting hypothesis, not measured lens calibration"],
            "evidence_note": "Slices and contrasts share each frame; only distinct payloads contribute temporal votes",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_dir", type=Path)
    parser.add_argument("profile_path", type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze_capture(args.capture_dir, args.profile_path), indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
