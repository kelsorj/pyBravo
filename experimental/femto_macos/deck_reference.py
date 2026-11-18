"""Build an offline deck-reference review from a saved Bolt capture and profile.

The resulting observations are experimental image correspondences. No camera,
controller, calibration store or depth decoder is opened by this module.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import yaml
from PIL import Image

from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    MAX_MANIFEST_BYTES,
    _CaptureReader,
    inspect_capture,
    parse_mipi_header,
)
from pybravo.profile.profile import BravoProfile
from pybravo.web.vision_scene import FRAME, expected_scene


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_deck_scene(profile_path: str | Path) -> dict:
    """Freeze pad geometry from explicit profile teachpoints, never defaults."""
    path = Path(profile_path).resolve(strict=True)
    raw = path.read_bytes()
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Profile exceeds the 2 MiB review limit")
    data = yaml.safe_load(raw)
    if not isinstance(data, dict) or not isinstance(data.get("teachpoints"), dict):
        raise ValueError("Explicit XYZ teachpoints for all nine deck positions are required")
    taught = data["teachpoints"]
    for position in range(1, 10):
        matches = [taught[key] for key in (str(position), position) if key in taught]
        if len(matches) != 1 or not isinstance(matches[0], dict):
            raise ValueError(f"Position {position} needs exactly one explicit XYZ teachpoint")
        for axis in ("x", "y", "z"):
            value = matches[0].get(axis)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError(f"Position {position} needs a finite explicit {axis.upper()} teachpoint")
    # Parsing configuration constructs no Bravo/controller and cannot move or
    # poll hardware. The explicit-data check above prevents loader fallbacks.
    profile = BravoProfile._from_dict(data)
    model = SimpleNamespace(profile=profile, _teachpoints=profile.teachpoints, _deck=None)
    scene = expected_scene(model)
    geometry = {
        "frame": FRAME,
        "boxes": [box for box in scene["boxes"] if box["kind"] == "pad"],
        "points": scene["points"],
    }
    if len(geometry["boxes"]) != 9 or len(geometry["points"]) != 36:
        raise ValueError("Profile did not produce all nine pads and 36 pad-top corners")
    return {
        **geometry,
        "sha256": _hash(_json(geometry).encode()),
        "profile_sha256": _hash(raw),
        "source": str(path),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "reference_kind": "configured_pad_geometry",
        "capture_time_geometry_confirmed": False,
    }


def candidate_planes(payload: bytes) -> np.ndarray:
    """Return raw codewords in the observed candidate layout, without decoding.

    This applies the pinned streamer's input preparation exactly, including
    its tail copy. The planar arrangement is empirically supported for this
    specific observed mode. It is not a general sensor-format decoder.
    """
    header = parse_mipi_header(payload)
    required = {"encoding": "stride2", "header_revision": 2, "width": 640,
                "height": 576, "mode": 4, "capture_count": 9, "output_format_raw": 11}
    if any(header.get(key) != value for key, value in required.items()):
        raise ValueError("Unsupported raw layout; only the observed mode-4 candidate is reviewable")
    if len(payload) != 7680 * 434 * 2:
        raise ValueError("Raw transport length does not match the observed mode-4 layout")
    raw_size = 640 * 576 * 2 * 9
    prefix = 320
    prepared = bytearray(payload[:raw_size + prefix])
    source = raw_size - 576 * 2
    prepared[raw_size:raw_size + prefix] = payload[source:source + prefix]
    return np.frombuffer(prepared, dtype="<u2", offset=prefix, count=raw_size // 2).reshape(9, 576, 640).copy()


def _png(plane: np.ndarray) -> str:
    # A fixed code-value display scale, not an IR intensity or distance scale.
    grey = np.rint(np.clip(plane.astype(np.float64), 0, 2047) * (255.0 / 2047)).astype(np.uint8)
    output = io.BytesIO()
    Image.fromarray(grey).save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def render_html(payload: dict, template: str) -> str:
    """Embed JSON as data, including labels that may contain HTML characters."""
    placeholder = "__FEMTO_REVIEW_DATA__"
    if template.count(placeholder) != 1:
        raise ValueError("Review template needs exactly one data placeholder")
    encoded = _json(payload).replace("<", "\\u003c").replace("&", "\\u0026")
    encoded = encoded.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return template.replace(placeholder, encoded)


def build_review(capture_dir: str | Path, profile_path: str | Path,
                 output_dir: str | Path, frame_index: int = 0, automatic: bool = False,
                 metric_reference: bool = False) -> Path:
    """Write a private, self-contained browser review; never save calibration."""
    output = Path(output_dir).resolve()
    if output.exists():
        raise ValueError("Output directory already exists; refusing to overwrite a review")
    if type(frame_index) is not int or frame_index < 0:
        raise ValueError("Frame index must be a nonnegative integer")
    if metric_reference and not automatic:
        raise ValueError("Metric references require automatic printed-label alignment")
    directory = Path(capture_dir).resolve(strict=True)
    reader = _CaptureReader(directory)
    try:
        original_manifest = reader.read("manifest.json", MAX_MANIFEST_BYTES)
        verification = inspect_capture(directory)
        if not verification["file_integrity_verified"]:
            raise ValueError("Capture verification failed: " + "; ".join(verification["errors"]))
        manifest = json.loads(original_manifest)
        if manifest["capture_kind"] != "raw_transport":
            raise ValueError("A raw sensor capture is required, not firmware data")
        if not manifest.get("complete"):
            raise ValueError("Use a completed capture for deck reference review")
        if frame_index >= len(manifest["frames"]):
            raise ValueError("Selected frame is not present in the capture")
        device, profile = manifest["device"], manifest["profile"]
        if (device.get("vendor_id"), device.get("product_id"), device.get("interface")) != (0x2BC5, 0x066B, 2):
            raise ValueError("Capture identity is not a Femto Bolt depth transport")
        if not isinstance(device.get("serial"), str) or not device["serial"].strip():
            raise ValueError("Capture needs a camera serial number")
        if any(profile.get(key) != value for key, value in {"width": 7680, "height": 434, "sdk_format": 8}.items()):
            raise ValueError("Capture profile does not match the observed raw mode")
        frame = manifest["frames"][frame_index]
        binary = reader.read(frame["file"], MAX_FRAME_BYTES, frame["bytes"])
        if _hash(binary) != frame["sha256"] or reader.read("manifest.json", MAX_MANIFEST_BYTES) != original_manifest:
            raise ValueError("Capture changed during review preparation")
    finally:
        reader.close()
    planes = candidate_planes(binary)
    header = parse_mipi_header(binary)
    scene = canonical_deck_scene(profile_path)
    capture = {
        "serial": device["serial"], "profile": profile,
        "manifest_sha256": _hash(original_manifest),
        "frame_index": frame_index, "frame_file": frame["file"], "frame_sha256": frame["sha256"],
        "sensor_frame_counter": header["frame_counter"],
        # Nanoseconds exceed JavaScript's exact integer range. Keep provenance
        # as text through browser import/export.
        "host_wall_ns": str(frame["host_wall_ns"]) if frame.get("host_wall_ns") is not None else None,
        "width": 640, "height": 576,
        "preview_layout": "experimental_planar_mode4_revision2_sdk_tail_copy",
        "display_mapping": "raw unsigned codewords linearly mapped from 0..2047 to 0..255",
        "sdk_revision": manifest.get("sdk_revision"),
    }
    payload = {
        "schema_version": 1, "kind": "femto_deck_reference_review", "capture": capture, "scene": scene,
        "phase_samples_decoded": False, "calibrated_depth_available": False,
        "views": [{"index": i, "label": f"Slice {i + 1}", "png_data_url": _png(plane)}
                  for i, plane in enumerate(planes)],
        "limitations": [
            "The recorded image shows uncalibrated sensor codes. Brightness is not distance.",
            "Choose the physical pad-top corner, not a corner of its printed card or labware.",
            "Only mark visible, identifiable corners. Leave obscured or uncertain corners unmarked.",
            "Deck geometry comes from the selected profile; its agreement with the capture must be reviewed.",
            "Drafts retain reference observations only. They do not calibrate depth or change robot settings.",
        ],
    }
    if automatic:
        # Import lazily: the alignment module reuses the verified image layout
        # helpers above. No production vision service or camera is opened.
        import cv2

        from experimental.femto_macos.auto_deck_alignment import analyze_capture

        alignment = analyze_capture(directory, profile_path)
        provenance = alignment["provenance"]
        if (provenance["manifest_sha256"] != capture["manifest_sha256"]
                or provenance["profile_sha256"] != scene["profile_sha256"]
                or provenance["scene_sha256"] != scene["sha256"]):
            raise ValueError("Capture or deck geometry changed during automatic alignment")
        payload["automatic_alignment"] = alignment
        if metric_reference:
            from experimental.femto_macos.metric_reference import analyze_alignment

            try:
                payload["metric_reference"] = analyze_alignment(alignment)
            except ValueError as exc:
                payload["metric_reference"] = {
                    "kind": "experimental_femto_metric_reference", "status": "insufficient_evidence",
                    "sensor_calibrated": False, "sensor_depth_measured": False,
                    "production_calibration_written": False, "references": [],
                    "messages": [f"Distance references unavailable: {exc}"],
                    "provenance": alignment["provenance"],
                }
        # A contrast-only view of the same pixel grid makes printed labels
        # easier to see. No numeric phase interpretation is assigned to it.
        proxy = np.rint(np.mean(np.bitwise_and(planes, 1023), axis=0) * 255.0 / 1023).astype(np.uint8)
        proxy = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(proxy)
        png = io.BytesIO()
        Image.fromarray(proxy).save(png, format="PNG")
        payload["views"].append({"index": 9, "label": "Printed-label contrast",
                                 "png_data_url": "data:image/png;base64," + base64.b64encode(png.getvalue()).decode(),
                                 "mapping": "Mean of low 10 raw-code bits over nine slices, scaled 0..1023 to 0..255, CLAHE 2.0/8x8; contrast only"})
        payload["limitations"] = [
            "Printed labels in the visible subset supply automatic image-to-deck references; unseen deck positions are not required.",
            "Solid outlines are detected marker corners. Dashed card outlines are model predictions and may extend outside measured support.",
            "The printed cards are assumed to lie flat, unturned and at the configured pad heights.",
            "The fixed-center image distortion model is provisional; neither factory intrinsics nor calibrated 3D depth are established.",
            "Whole-marker holdouts are internal prediction diagnostics, not independent physical validation.",
        ]
    template = Path(__file__).with_suffix(".html").read_text()
    html = render_html(payload, template)
    output.mkdir(parents=False, mode=0o700)
    (output / ".gitignore").write_text("*\n!.gitignore\n")
    (output / "reference.json").write_text(_json({key: value for key, value in payload.items() if key != "views"}) + "\n")
    if automatic:
        (output / "automatic_alignment.json").write_text(_json(payload["automatic_alignment"]) + "\n")
    if metric_reference:
        (output / "metric_reference.json").write_text(_json(payload["metric_reference"]) + "\n")
    page = output / "index.html"
    page.write_text(html)
    return page


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", required=True, type=Path)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--frame-index", type=int, default=0)
    parser.add_argument("--automatic", action="store_true", help="Detect printed labels and estimate local alignment without clicks")
    parser.add_argument("--metric-reference", action="store_true", help="Estimate camera-to-label reference ranges; requires --automatic")
    args = parser.parse_args()
    page = build_review(args.capture, args.profile, args.output, args.frame_index,
                        automatic=args.automatic, metric_reference=args.metric_reference)
    print(page)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
