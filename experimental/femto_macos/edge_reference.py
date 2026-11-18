"""Register a marked screenshot to saved raw image coordinates without deck geometry.

Colored strokes are user annotations, not independently detected physical edges.
Image-feature registration only transfers those annotations to the sensor grid.
Neither this module nor its report contains a depth calibration or hardware I/O.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from experimental.femto_macos.deck_reference import candidate_planes
from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    MAX_MANIFEST_BYTES,
    _CaptureReader,
    inspect_capture,
)

MIN_INLIERS = 30
MIN_INLIER_FRACTION = 0.5
MAX_REGISTRATION_RMS_PX = 1.0
MIN_HULL_FRACTION = 0.1
MAX_SCREENSHOT_BYTES = 64 * 1024 * 1024
MAX_SCREENSHOT_PIXELS = 16 * 1024 * 1024


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rgb(value: np.ndarray) -> np.ndarray:
    array = np.asarray(value)
    if array.ndim != 3 or array.shape[2] != 3 or array.dtype != np.uint8:
        raise ValueError("Screenshot must be an unsigned-byte RGB image")
    if min(array.shape[:2]) < 16 or np.prod(array.shape[:2]) > MAX_SCREENSHOT_PIXELS:
        raise ValueError("Screenshot dimensions exceed the supported bounds")
    return array


def _color_masks(rgb: np.ndarray) -> dict[str, np.ndarray]:
    red, green, blue = np.moveaxis(_rgb(rgb).astype(np.int16), 2, 0)
    return {
        "orange": (red >= 180) & (green > 120) & (green < 220) & (blue < 100) & (red - green > 25),
        "red": (red >= 180) & (green <= 120) & (blue < 100) & (red - green >= 70),
    }


def extract_annotation_lines(rgb: np.ndarray) -> list[dict]:
    """Fit straight centerlines to separate red/orange stroke components.

    End caps are projected onto each component's principal axis. This measures
    the drawn strokes only, including any placement error made by the annotator.
    Orange endpoints are left-to-right; red endpoints are top-to-bottom.
    """
    lines = []
    for color, mask in _color_masks(rgb).items():
        count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
        for index in range(1, count):
            if stats[index, cv2.CC_STAT_AREA] < 25:
                continue
            y, x = np.where(labels == index)
            points = np.column_stack((x, y)).astype(float)
            center = points.mean(axis=0)
            _, _, axes = np.linalg.svd(points - center, full_matrices=False)
            direction = axes[0]
            if direction[0] < 0:
                direction = -direction
            distance = (points - center) @ direction
            length = float(np.ptp(distance))
            width = float(np.sqrt(np.mean(((points - center) @ axes[1]) ** 2)))
            if length < 20 or width > 0.05 * length:
                continue
            endpoints = center + np.array([distance.min(), distance.max()])[:, None] * direction
            if color == "red":
                endpoints = endpoints[np.argsort(endpoints[:, 1])]
            lines.append({"color": color, "screenshot_endpoints_px": endpoints.tolist(),
                          "stroke_length_screenshot_px": length, "stroke_width_rms_screenshot_px": width,
                          "colored_pixel_count": len(points), "observation_kind": "user_drawn_stroke"})
    lines.sort(key=lambda item: (item["color"], np.mean(item["screenshot_endpoints_px"], axis=0)[1]))
    for color in ("orange", "red"):
        same_color = [line for line in lines if line["color"] == color]
        for index, line in enumerate(same_color):
            line["id"] = f"{color}_{index + 1}"
    return lines


def transform_points(points: np.ndarray, transform: np.ndarray) -> np.ndarray:
    points, transform = np.asarray(points, dtype=float), np.asarray(transform, dtype=float)
    if points.ndim != 2 or points.shape[1] != 2 or transform.shape != (2, 3):
        raise ValueError("Points need shape N x 2 and transform needs shape 2 x 3")
    if not np.isfinite(points).all() or not np.isfinite(transform).all():
        raise ValueError("Points and transform must be finite")
    return points @ transform[:, :2].T + transform[:, 2]


def _screenshot_features(rgb: np.ndarray):
    rgb = _rgb(rgb)
    masks = _color_masks(rgb)
    colored = masks["red"] | masks["orange"]
    excluded = cv2.dilate(colored.astype(np.uint8), np.ones((17, 17), np.uint8))
    valid_mask = np.where(excluded, 0, 255).astype(np.uint8)
    sift = cv2.SIFT_create(nfeatures=3500, contrastThreshold=0.015)
    return sift.detectAndCompute(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), valid_mask)


def _register(features, screenshot_shape: tuple, native_gray: np.ndarray) -> dict:
    native_gray = np.asarray(native_gray)
    if native_gray.ndim != 2 or native_gray.dtype != np.uint8 or min(native_gray.shape) < 16:
        raise ValueError("Native image must be an unsigned-byte grayscale image")
    source_keys, source_descriptors = features
    target_keys, target_descriptors = cv2.SIFT_create(nfeatures=3500, contrastThreshold=0.015).detectAndCompute(native_gray, None)
    result = {"accepted": False, "matches": 0, "inliers": 0, "transform": None,
              "rms_px": None, "messages": [], "method": "annotation_masked_sift_similarity_ransac"}
    if source_descriptors is None or target_descriptors is None or len(target_descriptors) < 2:
        result["messages"].append("Insufficient image features for registration")
        return result
    pairs = cv2.BFMatcher().knnMatch(source_descriptors, target_descriptors, k=2)
    matches = [pair[0] for pair in pairs if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance]
    result["matches"] = len(matches)
    if len(matches) < MIN_INLIERS:
        result["messages"].append("Too few matching image features")
        return result
    source = np.float32([source_keys[match.queryIdx].pt for match in matches])
    target = np.float32([target_keys[match.trainIdx].pt for match in matches])
    transform, selected = cv2.estimateAffinePartial2D(
        source, target, method=cv2.RANSAC, ransacReprojThreshold=2.0, maxIters=5000, confidence=0.999)
    if transform is None or not np.isfinite(transform).all():
        result["messages"].append("No finite similarity registration")
        return result
    selected = selected.ravel().astype(bool)
    errors = np.linalg.norm(transform_points(source[selected], transform) - target[selected], axis=1)
    inliers = int(selected.sum())
    rms = float(np.sqrt(np.mean(errors ** 2)))
    source_area = float(cv2.contourArea(cv2.convexHull(source[selected])))
    target_area = float(cv2.contourArea(cv2.convexHull(target[selected])))
    coverage = source_area / (screenshot_shape[0] * screenshot_shape[1])
    result.update({"transform": transform.tolist(), "inliers": inliers, "rms_px": rms,
                   "max_inlier_error_px": float(errors.max()), "inlier_fraction": inliers / len(matches),
                   "screenshot_hull_fraction": coverage, "native_hull_area_px2": target_area,
                   "scale_native_per_screenshot_pixel": float(np.linalg.norm(transform[:, 0]))})
    if inliers < MIN_INLIERS or inliers / len(matches) < MIN_INLIER_FRACTION:
        result["messages"].append("Too few mutually consistent matches")
    if rms > MAX_REGISTRATION_RMS_PX:
        result["messages"].append("Registration residual exceeds one native pixel RMS")
    if coverage < MIN_HULL_FRACTION:
        result["messages"].append("Matching features cover too little of the screenshot")
    result["accepted"] = not result["messages"]
    return result


def register_images(screenshot_rgb: np.ndarray, native_gray: np.ndarray) -> dict:
    """Image-only similarity registration; no world geometry is consulted."""
    return _register(_screenshot_features(screenshot_rgb), screenshot_rgb.shape, native_gray)


def analyze_capture(screenshot_path: str | Path, capture_dir: str | Path) -> dict:
    """Verify saved raw bytes, find the matching view, and transfer colored strokes."""
    screenshot_path = Path(screenshot_path).resolve(strict=True)
    if screenshot_path.stat().st_size > MAX_SCREENSHOT_BYTES:
        raise ValueError("Screenshot exceeds the 64 MiB limit")
    screenshot_bytes = screenshot_path.read_bytes()
    with Image.open(io.BytesIO(screenshot_bytes)) as opened:
        if opened.width * opened.height > MAX_SCREENSHOT_PIXELS:
            raise ValueError("Screenshot exceeds the pixel limit")
        rgb = _rgb(np.asarray(opened.convert("RGB")))
    lines = extract_annotation_lines(rgb)
    if not lines:
        raise ValueError("No sufficiently long red or orange annotation strokes were found")
    features = _screenshot_features(rgb)
    directory = Path(capture_dir).resolve(strict=True)
    reader = _CaptureReader(directory)
    candidates = []
    try:
        manifest_bytes = reader.read("manifest.json", MAX_MANIFEST_BYTES)
        verified = inspect_capture(directory)
        if not verified["file_integrity_verified"]:
            raise ValueError("Capture verification failed: " + "; ".join(verified["errors"]))
        manifest = json.loads(manifest_bytes)
        if manifest.get("capture_kind") != "raw_transport":
            raise ValueError("Registration requires a raw transport capture")
        for frame_index, frame in enumerate(manifest["frames"]):
            raw = reader.read(frame["file"], MAX_FRAME_BYTES, frame["bytes"])
            digest = _hash(raw)
            if digest != frame["sha256"].lower():
                raise ValueError("Raw frame changed after capture verification")
            planes = candidate_planes(raw)
            for slice_index, plane in enumerate(planes):
                for variant, maximum in (("raw11", 2047), ("low10", 1023)):
                    codes = plane if variant == "raw11" else np.bitwise_and(plane, 1023)
                    gray = np.rint(np.clip(codes, 0, maximum).astype(float) * (255.0 / maximum)).astype(np.uint8)
                    registration = _register(features, rgb.shape, gray)
                    candidates.append({**registration, "frame_index": frame_index, "slice_index": slice_index,
                                       "variant": variant, "frame_file": frame["file"], "frame_sha256": digest})
        if reader.read("manifest.json", MAX_MANIFEST_BYTES) != manifest_bytes:
            raise ValueError("Capture manifest changed during registration")
    finally:
        reader.close()
    accepted = sorted([item for item in candidates if item["accepted"]], key=lambda item: (-item["inliers"], item["rms_px"]))
    best = accepted[0] if accepted else None
    if best is not None:
        for line in lines:
            endpoints = transform_points(line["screenshot_endpoints_px"], best["transform"])
            inside = bool(np.all(endpoints >= 0) and np.all(endpoints < [640, 576]))
            line["inside_native_image"] = inside
            if inside:
                line["pixel_endpoints_px"] = endpoints.tolist()
            else:
                line["reason"] = "Annotation endpoints map outside the native image"
            line["registration_rms_px"] = best["rms_px"]
            line["stroke_width_rms_native_px"] = line["stroke_width_rms_screenshot_px"] * best["scale_native_per_screenshot_pixel"]
            line["physical_endpoint_accuracy_established"] = False
    return {
        "schema_version": 1, "kind": "experimental_annotated_image_registration",
        "status": "registered_annotations" if best else "unmatched_screenshot",
        "registration": best, "lines": lines, "candidate_count": len(candidates),
        "accepted_candidate_count": len(accepted), "top_candidates": accepted[:12],
        "file_integrity_verified": True, "depth_sensor_calibrated": False,
        "geometry_used_for_registration": False, "production_calibration_written": False,
        "provenance": {"screenshot": str(screenshot_path), "screenshot_sha256": _hash(screenshot_bytes),
                       "screenshot_size": [rgb.shape[1], rgb.shape[0]], "capture_directory": str(directory),
                       "manifest_sha256": _hash(manifest_bytes), "device": manifest.get("device"),
                       "native_size": [640, 576], "capture_complete": manifest.get("complete")},
        "thresholds": {"minimum_inliers": MIN_INLIERS, "minimum_inlier_fraction": MIN_INLIER_FRACTION,
                       "maximum_rms_px": MAX_REGISTRATION_RMS_PX, "minimum_screenshot_hull_fraction": MIN_HULL_FRACTION},
        "limitations": ["The marked lines identify approximate edges; their endpoints are not independently located pad corners",
                        "A low image-registration residual does not establish the accuracy of a hand-drawn annotation",
                        "Native coordinates are emitted only when screenshot registration passes the image-only checks"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("screenshot", type=Path)
    parser.add_argument("capture_dir", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = analyze_capture(args.screenshot, args.capture_dir)
    encoded = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        with args.output.open("x") as handle:
            handle.write(encoded)
    else:
        print(encoded, end="")
    return 0 if report["registration"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
