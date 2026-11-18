"""Compare candidate raw-signal repeatability within edge-supported pad regions.

This is an offline signal diagnostic, not a validated phase decoder or a depth
accuracy test. Image-derived geometry supplies approximate range and candidate
surface masks. Reported coverage is signal-test coverage, never depth coverage.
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
from scipy.stats import rankdata

from experimental.femto_macos.deck_reference import candidate_planes
from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    MAX_MANIFEST_BYTES,
    _CaptureReader,
    inspect_capture,
)
from pybravo.vision import deck_cards

WIDTH, HEIGHT = 640, 576
AMPLITUDE_FLOOR = 10.0
MIN_DISTINCT_FRAMES = 3
MIN_REGION_PIXELS = 25
INTERIOR_INSET_PX = 5.0
GRID_MM = 2.0
SOURCE = "https://github.com/LukeSchoen/OpenK4A/blob/f192ef34b3df2845d944c7065ce6d1ec4b7bdb7a/src/openk4a_frame.c#L200-L276"
DEPTH_MODE_SOURCE = "https://doc.orbbec.com/documentation/Orbbec%20Femto%20Bolt%20Documentation/Depth%20Camera%20%28Femto%20Bolt%29"


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _json_hash(value: Any) -> str:
    return _hash(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def candidate_phasors(codes: Any) -> np.ndarray:
    """Apply the explicit unvalidated signed-companding/three-tap hypothesis.

    Arithmetic is independently expressed from the public MIT sample-decoding
    experiment cited above. No foreign camera correction tables are used.
    """
    raw = np.asarray(codes)
    if raw.ndim != 3 or raw.shape[0] != 9 or raw.dtype.kind not in "ui":
        raise ValueError("Candidate samples must be nine unsigned/integer planes")
    if np.any(raw > 2047) or np.any(raw < 0):
        raise ValueError("Candidate companding supports only 11-bit codewords")
    raw = raw.astype(np.int32)
    magnitude = raw & 1023
    expanded = np.where(magnitude < 256, magnitude,
                        (128 + (magnitude & 127)) * np.left_shift(1, np.maximum((magnitude >> 7) - 1, 0)))
    taps = expanded * np.where(raw & 1024, -1, 1)
    a, b, c = taps[0::3], taps[1::3], taps[2::3]
    return (2 * a - b - c) + 1j * math.sqrt(3.0) * (c - b)


def circular_repeatability(signals: Any, amplitude_floor: float = AMPLITUDE_FLOOR) -> dict:
    """Per-pixel circular variation across distinct frames, with explicit masking."""
    values = np.asarray(signals)
    if values.ndim < 2 or len(values) < MIN_DISTINCT_FRAMES or not np.iscomplexobj(values):
        raise ValueError("At least three distinct frames of complex candidate signals are required")
    if not math.isfinite(amplitude_floor) or amplitude_floor <= 0 or not np.isfinite(values).all():
        raise ValueError("Signals and positive amplitude threshold must be finite")
    amplitude = np.abs(values) / 3.0
    qualified = amplitude >= amplitude_floor
    unit = np.divide(values, np.abs(values), out=np.zeros(values.shape, dtype=complex), where=qualified)
    mean = unit.mean(axis=0)
    return {"mean_phase": np.angle(mean),
            "temporal_sd": np.sqrt(np.maximum(-2.0 * np.log(np.clip(np.abs(mean), 1e-15, 1)), 0)),
            "mean_amplitude": amplitude.mean(axis=0), "qualified": qualified.all(axis=0)}


def _project_partial(model: dict, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    camera = points @ np.asarray(model["machine_to_camera"], float).T + np.asarray(model["translation_mm"], float)
    valid = np.isfinite(camera).all(axis=1) & (camera[:, 2] > 1e-6)
    uv = model["focal_px"] * camera[:, :2] / np.where(valid, camera[:, 2], 1)[:, None] / model["radial_scale_px"]
    radius = np.sum(uv * uv, axis=1)
    valid &= (1 + 3 * model["radial_k"] * radius) > 0
    pixels = uv * (1 + model["radial_k"] * radius[:, None]) * model["radial_scale_px"] + model["principal_point_px"]
    valid &= np.isfinite(pixels).all(axis=1)
    return pixels, valid


def _surface_mask(model: dict, lower: np.ndarray, upper: np.ndarray) -> np.ndarray:
    """Rasterize only locally valid cells of a model plane; clip to native image."""
    x = np.linspace(lower[0], upper[0], max(2, math.ceil((upper[0] - lower[0]) / GRID_MM) + 1))
    y = np.linspace(lower[1], upper[1], max(2, math.ceil((upper[1] - lower[1]) / GRID_MM) + 1))
    xx, yy = np.meshgrid(x, y)
    world = np.column_stack((xx.ravel(), yy.ravel(), np.full(xx.size, upper[2])))
    projected, valid = _project_partial(model, world)
    projected = projected.reshape(len(y), len(x), 2)
    valid = valid.reshape(len(y), len(x))
    mask = np.zeros((HEIGHT, WIDTH), np.uint8)
    for iy in range(len(y) - 1):
        for ix in range(len(x) - 1):
            if not valid[iy:iy + 2, ix:ix + 2].all():
                continue
            polygon = projected[[iy, iy, iy + 1, iy + 1], [ix, ix + 1, ix + 1, ix]]
            if (polygon.max(axis=0) < [0, 0]).any() or (polygon.min(axis=0) >= [WIDTH, HEIGHT]).any():
                continue
            # Huge projected cells signal an unusable projective neighborhood.
            if np.max(np.linalg.norm(polygon - np.roll(polygon, 1, axis=0), axis=1)) > 100:
                continue
            cv2.fillConvexPoly(mask, np.rint(polygon).astype(np.int32), 1)
    return mask.astype(bool)


def _observed_edge_mask(edges: list[dict]) -> np.ndarray:
    """Rasterize accepted support, without bridging long unobserved gaps."""
    mask = np.zeros((HEIGHT, WIDTH), np.uint8)
    for edge in edges:
        points = np.asarray(edge.get("measured_pixels_px", []), float)
        if not points.size:
            continue
        if points.ndim != 2 or points.shape[1] != 2 or not np.isfinite(points).all():
            raise ValueError("Observed edge support must contain finite pixel pairs")
        for point in points:
            cv2.circle(mask, tuple(np.rint(point).astype(int)), 0, 1, -1)
        for first, second in zip(points[:-1], points[1:]):
            if np.linalg.norm(second - first) <= 10:
                cv2.line(mask, tuple(np.rint(first).astype(int)), tuple(np.rint(second).astype(int)), 1)
    return mask.astype(bool)


def build_regions(scene: dict, model: dict, card_origins: dict, edge_survey: dict,
                  roi_translations_mm: dict | None = None) -> list[dict]:
    """Build explicit model-projected masks, gated by observed edge support.

    Two adjacent accepted edges qualify a pad for exploratory between-pad
    comparisons. This does not prove the entire modeled interior is visible.
    """
    shifts = {int(key): np.asarray(value, float) for key, value in (roi_translations_mm or {}).items()}
    for shift in shifts.values():
        if shift.shape != (3,) or not np.isfinite(shift).all() or abs(shift[2]) > 1e-9:
            raise ValueError("Exploratory ROI translations must be finite XY-only vectors")
    pads = {int(pad["position"]): pad for pad in edge_survey.get("pads", [])}
    if len(pads) != len(edge_survey.get("pads", [])):
        raise ValueError("Boundary survey repeats a pad position")
    accepted = {}
    for edge in edge_survey.get("edges", []):
        if edge.get("accepted") is True:
            accepted.setdefault(int(edge["position"]), []).append(edge)
    result = []
    for box in scene["boxes"]:
        if box.get("kind") != "pad":
            continue
        position = int(box["location"])
        lower, upper = np.asarray(box["lower_mm"], float), np.asarray(box["upper_mm"], float)
        if lower.shape != (3,) or upper.shape != (3,) or not np.isfinite([lower, upper]).all() or np.any(upper <= lower):
            raise ValueError("Pad boxes need finite increasing bounds")
        shift = shifts.get(position, np.zeros(3))
        lower, upper = lower + shift, upper + shift
        mask = _surface_mask(model, lower, upper)
        markers = np.zeros((HEIGHT, WIDTH), bool)
        if str(position) not in card_origins:
            raise ValueError(f"Missing canonical printed-card origin for position {position}")
        origin = np.asarray(card_origins[str(position)], float) + shift
        for marker in deck_cards.card_layout(position)["markers"]:
            lo = origin + [marker["x_mm"], marker["y_mm"], 0]
            hi = lo + [marker["size_mm"], marker["size_mm"], 0]
            markers |= _surface_mask(model, lo, hi)
        markers = cv2.dilate(markers.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
        # Pad/frame boundary are both excluded. Padding gives native image
        # edges an explicit zero boundary during the distance transform.
        distance = cv2.distanceTransform(np.pad(mask.astype(np.uint8), 1), cv2.DIST_L2, 5)[1:-1, 1:-1]
        interior = mask & (distance >= INTERIOR_INSET_PX) & ~markers
        support = accepted.get(position, [])
        observed_edges = _observed_edge_mask(support)
        edge_band = np.zeros((HEIGHT, WIDTH), bool)
        if observed_edges.any():
            observed_distance = cv2.distanceTransform((~observed_edges).astype(np.uint8), cv2.DIST_L2, 5)
            interior &= observed_distance >= INTERIOR_INSET_PX
            edge_band = mask & (observed_distance > 0) & (observed_distance <= 3) & ~markers
        sides = {edge["id"].split("/")[-1] for edge in support}
        adjacent = bool(sides & {"back", "front"} and sides & {"left", "right"})
        if not adjacent:
            # Alternate edge IDs can supply canonical endpoint directions.
            families = {edge.get("direction") for edge in support if edge.get("direction") in ("x", "y")}
            adjacent = len(families) == 2
        center = (lower + upper) / 2
        center[2] = upper[2]
        eye = np.asarray(model["camera_position_machine_mm"], float)
        range_mm = float(np.linalg.norm(center - eye))
        camera_center = center @ np.asarray(model["machine_to_camera"], float).T + model["translation_mm"]
        axial_mm = float(camera_center[2])
        enough = bool(np.count_nonzero(interior) >= MIN_REGION_PIXELS)
        result.append({"position": position, "model_range_mm": range_mm, "model_axial_depth_mm": axial_mm,
                       "roi_translation_world_mm": shift.tolist(),
                       "roi_placement": "exploratory_xy_translation" if position in shifts else "nominal_model",
                       "model_center_world_mm": center.tolist(), "accepted_edge_ids": [e["id"] for e in support],
                       "boundary_supported": bool(support), "two_adjacent_edges_supported": adjacent,
                       "eligible_for_range_comparison": adjacent and enough,
                       "full_outline_observed": pads.get(position, {}).get("full_outline_observed", False),
                       "interior_mask": interior, "edge_band_mask": edge_band, "marker_mask": mask & markers,
                       "candidate_surface_mask": mask,
                       "reason": None if adjacent and enough else "Needs two adjacent observed pad sides and at least 25 inset non-marker pixels",
                       "roi_source": "Model-projected surface, gated by independent boundary observations; no per-pixel surface identity is established",
                       "edge_adjacent_roi_source": "Within 3 pixels of accepted observed edge support, inside projected pad; exact edge pixels excluded",
                       "model_axial_depth_below_nfov_qualified_minimum": axial_mm < 500.0})
    if len({pad["position"] for pad in result}) != len(result):
        raise ValueError("Scene repeats a pad position")
    if shifts.keys() - {pad["position"] for pad in result}:
        raise ValueError("ROI translations name a pad missing from the scene")
    if result:
        # An image pixel projected onto multiple pads has ambiguous ownership.
        # Exclude it from every candidate region instead of selecting a surface
        # using the same provisional model that is being evaluated.
        overlap = np.sum([pad["candidate_surface_mask"] for pad in result], axis=0) > 1
        for pad in result:
            pad["ambiguous_overlap_pixels_excluded"] = int(np.count_nonzero(pad["interior_mask"] & overlap))
            for key in ("interior_mask", "edge_band_mask", "marker_mask"):
                pad[key] &= ~overlap
            if np.count_nonzero(pad["interior_mask"]) < MIN_REGION_PIXELS:
                pad["eligible_for_range_comparison"] = False
                pad["reason"] = "Fewer than 25 unambiguous inset non-marker pixels"
    return result


def _region_summary(mask: np.ndarray, stats: dict, zero_fraction: np.ndarray, extreme_fraction: np.ndarray) -> list[dict]:
    count = int(mask.sum())
    results = []
    for group in range(3):
        qualified = mask & stats["qualified"][group]
        n = int(qualified.sum())
        mean_phase = stats["mean_phase"][group][qualified]
        spatial_coherence = float(abs(np.exp(1j * mean_phase).mean())) if n else None
        results.append({"candidate_group": group, "candidate_pixels": count, "qualified_signal_pixels": n,
                        "qualified_signal_fraction": n / count if count else None,
                        "median_temporal_phase_sd_radians": float(np.median(stats["temporal_sd"][group][qualified])) if n else None,
                        "p90_temporal_phase_sd_radians": float(np.percentile(stats["temporal_sd"][group][qualified], 90)) if n else None,
                        "median_amplitude_arbitrary_units": float(np.median(stats["mean_amplitude"][group][qualified])) if n else None,
                        "spatial_phase_circular_sd_radians": math.sqrt(max(-2 * math.log(max(spatial_coherence, 1e-15)), 0)) if n else None,
                        "zero_code_fraction": float(np.mean(zero_fraction[group][mask])) if count else None,
                        "maximum_magnitude_code_fraction": float(np.mean(extreme_fraction[group][mask])) if count else None})
    return results


def range_associations(pads: list[dict]) -> list[dict]:
    """Descriptive between-pad associations; pixels are not independent trials."""
    positions = [int(pad["position"]) for pad in pads]
    if len(set(positions)) != len(positions):
        raise ValueError("Repeated positions are not independent pad measurements")
    results = []
    for group in range(3):
        included = []
        for pad in pads:
            if not pad["eligible_for_range_comparison"]:
                continue
            metric = pad["interior"][group]
            distance, noise = pad["model_range_mm"], metric["median_temporal_phase_sd_radians"]
            if not math.isfinite(distance) or distance <= 0:
                raise ValueError("Model ranges must be finite and positive")
            if noise is not None and (not math.isfinite(noise) or noise < 0):
                raise ValueError("Phase variation must be finite and nonnegative")
            if metric["qualified_signal_pixels"] >= MIN_REGION_PIXELS and metric["median_temporal_phase_sd_radians"] is not None:
                included.append((pad["position"], pad["model_range_mm"], metric["median_temporal_phase_sd_radians"]))
        entry = {"candidate_group": group, "independent_pad_count": len(included),
                 "positions": [item[0] for item in included], "available": False,
                 "range_definition": "Provisional camera-to-pad-center Euclidean range, not sensor axial depth",
                 "distance_accuracy_trend_established": False}
        if len(included) < 3:
            entry["reason"] = "At least three independent boundary-supported pad regions are required"
        else:
            values = np.asarray(included, float)
            distances, noise = values[:, 1], values[:, 2]
            if np.ptp(distances) < 1 or np.ptp(noise) <= 1e-12:
                entry["reason"] = "Range or temporal-noise variation is insufficient for an association"
            else:
                correlation = float(np.corrcoef(rankdata(distances), rankdata(noise))[0, 1])
                order = np.argsort(distances)
                half = len(order) // 2
                near, far = order[:half], order[-half:]
                near_noise, far_noise = float(np.median(noise[near])), float(np.median(noise[far]))
                entry.update({"available": True, "spearman_range_temporal_noise": correlation,
                              "near_positions": values[near, 0].astype(int).tolist(), "far_positions": values[far, 0].astype(int).tolist(),
                              "near_median_phase_sd_radians": near_noise, "far_median_phase_sd_radians": far_noise,
                              "far_to_near_phase_noise_ratio": far_noise / near_noise if near_noise > 0 else None,
                              "interpretation": "Association only; angle, material, image region, occlusion and assumed decoding differ across pads"})
        results.append(entry)
    return results


def analyze_capture(capture_dir: str | Path, scene: dict, model: dict, card_origins: dict, edge_survey: dict,
                    roi_translations_mm: dict | None = None) -> dict:
    """Read verified distinct payloads and compare regions without changing hardware."""
    regions = build_regions(scene, model, card_origins, edge_survey, roi_translations_mm)
    directory = Path(capture_dir).resolve(strict=True)
    reader = _CaptureReader(directory)
    sums = np.zeros((3, HEIGHT, WIDTH), complex)
    amplitudes = np.zeros((3, HEIGHT, WIDTH), float)
    qualified_all = np.ones((3, HEIGHT, WIDTH), bool)
    zero, extreme = np.zeros((3, HEIGHT, WIDTH)), np.zeros((3, HEIGHT, WIDTH))
    frames, seen = [], set()
    try:
        original = reader.read("manifest.json", MAX_MANIFEST_BYTES)
        verified = inspect_capture(directory)
        if not verified["file_integrity_verified"]:
            raise ValueError("Saved capture failed integrity verification")
        manifest = json.loads(original)
        if manifest.get("capture_kind") != "raw_transport":
            raise ValueError("Raw transport capture required")
        supplied = edge_survey.get("provenance", {})
        observed = any(edge.get("accepted") is True for edge in edge_survey.get("edges", []))
        for key, expected in (("manifest_sha256", _hash(original)), ("scene_sha256", _json_hash(scene)),
                              ("model_sha256", _json_hash(model))):
            if observed and key not in supplied:
                raise ValueError(f"Accepted boundary observations require matching {key} provenance")
            if key in supplied and supplied[key] != expected:
                raise ValueError(f"Boundary survey {key} does not match this signal survey")
        for index, frame in enumerate(manifest["frames"]):
            payload = reader.read(frame["file"], MAX_FRAME_BYTES, frame["bytes"])
            digest = _hash(payload)
            if digest != frame["sha256"].lower():
                raise ValueError("Frame changed after capture verification")
            frames.append({"index": index, "sha256": digest, "duplicate": digest in seen})
            if digest in seen:
                continue
            seen.add(digest)
            codes = candidate_planes(payload)
            signal = candidate_phasors(codes)
            amplitude = np.abs(signal) / 3.0
            qualified = amplitude >= AMPLITUDE_FLOOR
            sums += np.divide(signal, np.abs(signal), out=np.zeros(signal.shape, complex), where=qualified)
            amplitudes += amplitude
            qualified_all &= qualified
            zero += (codes.reshape(3, 3, HEIGHT, WIDTH) == 0).mean(axis=1)
            extreme += ((codes.reshape(3, 3, HEIGHT, WIDTH) & 1023) == 1023).mean(axis=1)
        if reader.read("manifest.json", MAX_MANIFEST_BYTES) != original:
            raise ValueError("Manifest changed during survey")
    finally:
        reader.close()
    if len(seen) < MIN_DISTINCT_FRAMES:
        raise ValueError("At least three distinct verified frames are required")
    n = len(seen)
    mean = sums / n
    stats = {"mean_phase": np.angle(mean), "mean_amplitude": amplitudes / n, "qualified": qualified_all,
             "temporal_sd": np.sqrt(np.maximum(-2 * np.log(np.clip(np.abs(mean), 1e-15, 1)), 0))}
    pads = []
    for region in regions:
        item = {key: value for key, value in region.items() if not key.endswith("_mask")}
        for name, mask_key in (("interior", "interior_mask"), ("edge_adjacent", "edge_band_mask"), ("printed_marker_regions", "marker_mask")):
            item[name] = _region_summary(region[mask_key], stats, zero / n, extreme / n)
        pads.append(item)
    return {"schema_version": 1, "kind": "experimental_edge_supported_raw_signal_survey",
            "sensor_calibrated": False, "metric_depth_available": False, "phase_decode_validated": False,
            "sensor_accuracy_measured": False, "production_calibration_written": False,
            "pads": pads, "range_associations": range_associations(pads),
            "provenance": {"capture_directory": str(directory), "manifest_sha256": _hash(original), "frames": frames,
                           "distinct_frames": n, "scene_sha256": _json_hash(scene), "model_sha256": _json_hash(model),
                           "card_origins_sha256": _json_hash(card_origins),
                           "roi_translations_mm": {str(pad["position"]): pad["roi_translation_world_mm"]
                                                   for pad in pads if pad["roi_placement"] == "exploratory_xy_translation"},
                           "edge_survey_sha256": _json_hash(edge_survey), "sample_hypothesis_source": SOURCE,
                           "depth_mode_qualification_source": DEPTH_MODE_SOURCE},
            "thresholds": {"candidate_amplitude_floor_arbitrary_units": AMPLITUDE_FLOOR,
                           "minimum_distinct_frames": MIN_DISTINCT_FRAMES, "interior_inset_px": INTERIOR_INSET_PX,
                           "minimum_region_pixels": MIN_REGION_PIXELS, "minimum_adjacent_supported_edges": 2},
            "assumptions": ["Nine candidate planes and signed companding are unvalidated format hypotheses",
                            "Contiguous triplets are treated as ideal equally spaced differential samples",
                            "Pad regions and ranges come from a provisional optical/deck model",
                            "Accepted edges are candidate image-to-pad associations; physical body versus printed-card boundary identity is not independently established",
                            "Boundary observations do not establish that every pixel in a projected pad interior shows that pad",
                            "Pixels projected onto multiple pads are excluded from all candidate regions",
                            "Interiors avoid model boundaries and accepted observed edges; edge-adjacent summaries use observed support only",
                            "Marker squares are excluded from the primary interior summary; other printed features may remain",
                            "Low temporal phase variation is repeatability, not distance accuracy",
                            "Zero/extreme code fractions are descriptive raw statistics, not validated saturation flags",
                            "Pad center radial ranges and axial depths are optical-model estimates, not measured sensor depth",
                            "The published NFOV minimum is 500 mm axial depth; being nearer does not imply absence of raw signal",
                            "A near/far association cannot isolate range from reflectivity, angle, occlusion or image location"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_dir", type=Path)
    parser.add_argument("scene_report", type=Path)
    parser.add_argument("geometry_report", type=Path)
    parser.add_argument("edge_survey", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    scene = json.loads(args.scene_report.read_text())
    geometry = json.loads(args.geometry_report.read_text())
    report = analyze_capture(args.capture_dir, scene.get("scene", scene), geometry["combined"]["model"],
                             geometry["provenance"]["card_origins"]["cards"], json.loads(args.edge_survey.read_text()))
    encoded = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        with args.output.open("x") as handle:
            handle.write(encoded)
    else:
        print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
