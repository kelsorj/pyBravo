from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np
import yaml
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from pybravo.vision import hub_api
from pybravo.vision.calibration import (
    DeckCalibration,
    draw_roi_overlays,
    load_calibration,
    save_calibration,
    save_reference_image,
)
from pybravo.vision.camera import FemtoBoltCamera, StaticImageSource, create_camera_source
from pybravo.vision.config import load_camera_configs
from pybravo.vision.detector import (
    capture_depth_baselines_with_diagnostics,
    detect_occupancy,
)
from pybravo.vision.hub import CameraHub

logger = logging.getLogger(__name__)

_CALIBRATION_PATH = Path(__file__).resolve().parents[1] / "config" / "vision_calibration.yaml"
_REFERENCE_DIR = Path(__file__).resolve().parents[1] / "config" / "vision_reference"


class CalibrationRunRequest(BaseModel):
    machine_id: str = ""
    notes: str = ""


class VerifyRequest(BaseModel):
    expected_scene: dict[str, Any]


class CaptureBaselineRequest(BaseModel):
    """Request to capture depth baselines for the empty deck."""
    pass


# ---------------------------------------------------------------------------
# Camera singleton
# ---------------------------------------------------------------------------

_camera_source: Optional[FemtoBoltCamera | StaticImageSource] = None
_camera_source_lock = threading.Lock()
_preview_cache: dict[str, Any] = {
    "captured_at": 0.0,
    "rgb_jpeg": None,
    "depth_jpeg": None,
    "native_depth_jpeg": None,
}
_preview_lock = threading.Lock()
_PREVIEW_INTERVAL_S = 1.0 / 30.0
_PREVIEW_POLL_INTERVAL_S = 1.0 / 120.0
_PREVIEW_WAIT_TIMEOUT_S = 0.25
_STREAM_BOUNDARY = "frame"


class _HubDepthCamera:
    """Use the hub's paired frames without opening a second device pipeline."""

    def __init__(self, source, config):
        self.source = source
        self.config = config

    @property
    def device_info(self):
        return getattr(self.source, "device_info", {}) or {}

    def capture(self):
        if hasattr(self.source, "capture"):
            return self.source.capture()
        frame = self.source.latest_camera_frame()
        if frame is None or time.time() - frame.timestamp > 2.0:
            raise RuntimeError(f"Depth camera {self.config.id} has no fresh paired frame")
        return frame


def _depth_config():
    selected = [c for c in hub_api.get_hub().configs() if c.enabled and "depth" in c.roles]
    if len(selected) > 1:
        raise RuntimeError("More than one camera has the depth role. Select one back depth camera.")
    return selected[0] if selected else None


def _camera_identity(source, frame) -> dict[str, Any] | None:
    if not isinstance(source, _HubDepthCamera):
        return None
    info = deepcopy(source.device_info)
    depth = getattr(frame, "depth", None)
    return {
        "provider": source.config.kind,
        "serial": str(info.get("serial") or info.get("serial_number") or source.config.options.get("serial") or ""),
        "color_size": [int(frame.color.shape[1]), int(frame.color.shape[0])],
        "depth_size": [int(depth.shape[1]), int(depth.shape[0])] if depth is not None else None,
        "depth_aligned_to_color": bool(getattr(frame, "depth_aligned_to_color", False)),
        "color_profile": info.get("color_profile"),
        "depth_profile": info.get("depth_profile"),
        "color_intrinsics": deepcopy(getattr(frame, "color_intrinsics", None)),
        "native_depth_intrinsics": deepcopy(getattr(frame, "native_depth_intrinsics", None)),
        "depth_to_color_extrinsics": deepcopy(getattr(frame, "depth_to_color_extrinsics", None)),
    }


def _calibration_match(calibration, identity, *, require_identity: bool = False) -> dict[str, Any]:
    saved = getattr(calibration, "camera_identity", None) if calibration else None
    if calibration is None:
        return {"compatible": False, "reason": "No deck calibration has been saved."}
    if require_identity and identity is None:
        return {
            "compatible": False,
            "reason": "The selected depth camera has no fresh sensor identity. Saved deck calibration cannot be checked until that camera is available.",
        }
    if identity is None and saved is None:
        return {"compatible": True, "reason": "Legacy camera calibration."}
    if identity is not None and saved == identity:
        return {"compatible": True, "reason": "Calibration matches this sensor and stream geometry."}
    return {
        "compatible": False,
        "reason": "Saved deck calibration belongs to another or unidentified camera. Start Guided Calibration for this sensor, then capture new empty-deck baselines.",
    }


def _depth_metrics(frame, *, native: bool = False) -> dict[str, Any]:
    depth = getattr(frame, "depth", None)
    raw = getattr(frame, "native_depth_raw" if native else "depth_raw", None)
    scale = getattr(frame, "depth_scale_m", None)
    if (native and (raw is None or scale is None)) or (not native and depth is None):
        return {"available": False, "supported": False, "valid_fraction": 0.0}
    values = np.asarray(raw, dtype=np.float64) * scale * 1000.0 if raw is not None and scale is not None else np.asarray(depth)
    valid = np.isfinite(values) & (values > 0)
    measured = values[valid]
    return {
        "available": bool(measured.size),
        "supported": True,
        "valid_fraction": float(np.mean(valid)) if values.size else 0.0,
        "min_mm": float(np.min(measured)) if measured.size else None,
        "median_mm": float(np.median(measured)) if measured.size else None,
        "max_mm": float(np.max(measured)) if measured.size else None,
        "aligned_to_color": not native and bool(getattr(frame, "depth_aligned_to_color", False)),
        "size": [int(values.shape[1]), int(values.shape[0])],
        "fov": frame.depth_fov(native=native) if hasattr(frame, "depth_fov") else None,
    }


def _encode_jpeg(image, quality: int = 85) -> bytes:
    cv2 = __import__("cv2")
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("JPEG encoding failed")
    return buf.tobytes()


def _preview_payload(force: bool = False) -> dict[str, Any]:
    """Encode one fresh paired frame once, shared by every preview reader.

    ``force`` is retained for callers of the older preview helper. It never
    bypasses the paired-frame cache or makes an old camera frame fresh.
    """
    global _preview_cache
    with _preview_lock:
        source = _get_camera()
        owner = source.source if isinstance(source, _HubDepthCamera) else source
        try:
            calibration_revision = _CALIBRATION_PATH.stat().st_mtime_ns
        except OSError:
            calibration_revision = None
        same_source = _preview_cache.get("_source") is owner
        same_calibration = _preview_cache.get("_calibration_revision") == calibration_revision
        # Legacy direct-capture sources do not provide a shared frame buffer.
        # Share their latest completed render for at most one display interval.
        if (not isinstance(source, _HubDepthCamera) and same_source and same_calibration
                and time.monotonic() - _preview_cache.get("_rendered_at", 0.0) < _PREVIEW_INTERVAL_S):
            return _preview_cache
        # A disconnected hub source must raise here, even if a render is cached.
        frame = source.capture()
        captured_at = float(frame.timestamp)
        if same_source and same_calibration and _preview_cache.get("captured_at") == captured_at:
            return _preview_cache
        identity = _camera_identity(source, frame)
        if same_source and same_calibration and _preview_cache.get("_identity") == identity:
            calibration = _preview_cache.get("_calibration")
        else:
            calibration = load_calibration()
            if not _calibration_match(calibration, identity)["compatible"]:
                calibration = None
        rgb_jpeg = _encode_jpeg(draw_roi_overlays(frame.color, calibration), quality=72)
        depth_vis = frame.depth_colorized()
        depth_jpeg = None if depth_vis is None else _encode_jpeg(draw_roi_overlays(depth_vis, calibration), quality=72)
        native_vis = frame.depth_colorized(native=True)
        # RGB calibration polygons do not belong to the native depth raster.
        native_jpeg = None if native_vis is None else _encode_jpeg(native_vis, quality=72)
        payload = {
            "captured_at": captured_at,
            "frame_number": int(_preview_cache.get("frame_number", 0)) + 1,
            "rgb_jpeg": rgb_jpeg, "depth_jpeg": depth_jpeg, "native_depth_jpeg": native_jpeg,
            "_source": owner, "_calibration_revision": calibration_revision,
            "_identity": identity, "_calibration": calibration,
            "_rendered_at": time.monotonic(),
        }
        # Return immutable-by-convention snapshots: a later render cannot change
        # the timestamp associated with bytes another stream is already sending.
        _preview_cache = payload
        return payload


def _preview_key(which: str) -> str:
    return {"depth": "depth_jpeg", "native_depth": "native_depth_jpeg"}.get(which, "rgb_jpeg")


async def _mjpeg_stream(which: str):
    """Preview pictures as a multipart stream, for as long as there is a picture to send.

    Each picture is made on a worker thread and the wait between pictures is
    an ordinary await, so a reader that leaves, or the service stopping, ends
    the stream there and then. When there is no picture of the kind asked
    for, the stream ends. It must: a stream that sends nothing and never ends
    cannot be stopped from outside, and the thread making it would keep the
    whole service from exiting.
    """
    key = _preview_key(which)
    last_stamp = None
    last_owner = None
    waiting_owner = None
    ring_sequence = None
    while True:
        started = time.monotonic()
        try:
            payload = await asyncio.to_thread(_preview_payload)
        except Exception as exc:
            logger.warning("Preview stream ended: %s", exc)
            return
        jpeg_bytes = payload.get(key)
        if jpeg_bytes is None:
            return
        stamp = payload.get("captured_at")
        owner = payload.get("_source")
        # Older payload producers without capture stamps remain streamable;
        # actual camera payloads always carry their source frame's timestamp.
        if stamp is None or stamp != last_stamp or owner is not last_owner:
            last_stamp, last_owner = stamp, owner
            timestamp_headers = "" if stamp is None else f"X-Capture-Timestamp: {stamp:.9f}\r\n"
            if payload.get("frame_number") is not None:
                timestamp_headers += f"X-Frame-Number: {payload['frame_number']}\r\n"
            yield (
                f"--{_STREAM_BOUNDARY}\r\n"
                "Content-Type: image/jpeg\r\n"
                + timestamp_headers
                + f"Content-Length: {len(jpeg_bytes)}\r\n\r\n"
            ).encode("ascii") + jpeg_bytes + b"\r\n"
        ring = getattr(owner, "ring", None)
        if ring is not None and stamp is not None:
            # The source's publish notification follows its paired-frame cache
            # update. Follow that clock instead of an independent display timer:
            # slightly late 30 Hz sleeps otherwise skip 30 Hz camera frames.
            if owner is not waiting_owner:
                waiting_owner, ring_sequence = owner, None
            try:
                # Match the rendered capture, not ring.latest(): another frame
                # may have arrived while JPEG encoding was in progress. If the
                # capture has not been published yet, this finds its predecessor
                # and the notification wakes us once for that same capture.
                published = ring.nearest(stamp)
                if published is not None:
                    ring_sequence = max(ring_sequence or 0, published.seq)
                newer = await asyncio.to_thread(ring.wait_newer, ring_sequence, _PREVIEW_WAIT_TIMEOUT_S)
                if newer is not None:
                    # Advance even after a duplicate capture, avoiding a busy
                    # loop when publication followed the first render.
                    ring_sequence = newer.seq
            except Exception as exc:
                logger.warning("Preview frame wait ended: %s", exc)
                return
        else:
            # Direct-capture sources lack notifications. Poll stamped frames
            # faster than their camera clock to avoid phase/jitter aliasing;
            # the render cache keeps duplicate polls cheap. Older producers
            # without timestamps retain the ordinary 30 Hz display budget.
            interval = _PREVIEW_INTERVAL_S if stamp is None else _PREVIEW_POLL_INTERVAL_S
            await asyncio.sleep(max(0.001, interval - (time.monotonic() - started)))


async def _stream_response(which: str) -> Response:
    """A preview stream, or a plain refusal when there is nothing of that kind to stream."""
    try:
        payload = await asyncio.to_thread(_preview_payload)
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"Preview unavailable: {exc}"}, status_code=503)
    if payload.get(_preview_key(which)) is None:
        return JSONResponse({"ok": False, "message": f"No {which} picture is available"}, status_code=503)
    return StreamingResponse(_mjpeg_stream(which),
                             media_type=f"multipart/x-mixed-replace; boundary={_STREAM_BOUNDARY}")


def _get_camera() -> FemtoBoltCamera | StaticImageSource | _HubDepthCamera:
    """Return the camera singleton, initializing on first call."""
    with _camera_source_lock:
        return _get_camera_locked()


def _get_camera_locked() -> FemtoBoltCamera | StaticImageSource | _HubDepthCamera:
    """Serialize legacy initialization while status and previews run on workers."""
    global _camera_source
    configured = _depth_config()
    if configured is not None:
        if configured.kind not in {"realsense", "orbbec", "femto_bridge"}:
            raise RuntimeError(f"Camera {configured.id} uses {configured.kind}, which does not supply depth")
        try:
            source = hub_api.get_hub().get(configured.id)
        except KeyError as exc:
            raise RuntimeError(f"Configured depth camera {configured.id} is unavailable") from exc
        # The hub owns this device. A previous legacy connection must release it.
        if _camera_source is not None:
            _camera_source.close()
            _camera_source = None
        return _HubDepthCamera(source, configured)
    explicit_static_path = os.getenv("PYBRAVO_VISION_STATIC_IMAGE")
    if _camera_source is not None and _camera_source.is_open:
        if explicit_static_path or isinstance(_camera_source, FemtoBoltCamera):
            return _camera_source
        try:
            live_source = create_camera_source(static_image=None)
            if _camera_source is not None:
                _camera_source.close()
            _camera_source = live_source
            logger.info("Switched vision service from static reference image to live Femto camera")
            return _camera_source
        except Exception:
            return _camera_source

    static_fallback_path: str | None = None
    if explicit_static_path:
        static_fallback_path = explicit_static_path
    else:
        ref = _REFERENCE_DIR / "deck_reference.png"
        if ref.exists():
            static_fallback_path = str(ref)

    try:
        _camera_source = create_camera_source(static_image=None)
        logger.info("Vision service using live Femto camera")
    except Exception as live_error:
        if static_fallback_path:
            logger.warning(
                "Live Femto camera unavailable (%s); falling back to static reference image %s",
                live_error,
                static_fallback_path,
            )
            _camera_source = create_camera_source(static_image=static_fallback_path)
        else:
            logger.error("Failed to initialize camera: %s", live_error)
            raise

    return _camera_source


def _camera_status() -> dict[str, Any]:
    """Report camera/SDK availability."""
    try:
        source = _get_camera()
        if isinstance(source, _HubDepthCamera):
            state = source.source.status()
            frame = source.capture()
            depth = _depth_metrics(frame)
            return {
                "camera_available": True,
                "mode": source.config.kind,
                "provider": source.config.kind,
                "configured_depth": True,
                "camera_id": source.config.id,
                "name": source.config.name or source.config.id,
                "sdk_available": True,
                "device_access": state.get("device_access"),
                "camera_detected": state.get("camera_detected"),
                "device_info": source.device_info,
                "identity": _camera_identity(source, frame),
                "depth": depth,
                "native_depth": _depth_metrics(frame, native=True),
                "fps": state.get("fps"),
                "last_frame_age_s": state.get("last_frame_age_s"),
                "message": "Live paired RGB and depth frames" if depth["available"] else "Camera is streaming, but no valid depth pixels were measured.",
            }
        if isinstance(source, StaticImageSource):
            return {
                "camera_available": True,
                "mode": "static_image",
                "native_depth": {"supported": False},
                "sdk_available": False,
                "message": "Using static reference image (no live camera)",
            }
        elif isinstance(source, FemtoBoltCamera):
            return {
                "camera_available": True,
                "mode": "femto_bolt",
                "native_depth": {"supported": False},
                "provider": "orbbec",
                "sdk_available": True,
                "device_info": source.device_info,
                "message": "Femto Bolt connected",
            }
        return {"camera_available": True, "mode": "unknown", "sdk_available": True}
    except Exception as e:
        failed = {
            "camera_available": False,
            "mode": "none",
            "message": str(e),
        }
        try:
            failed["configured_depth"] = any(c.enabled and "depth" in c.roles for c in hub_api.get_hub().configs())
            configured = _depth_config()
            if configured is not None:
                state = next((s for s in hub_api.get_hub().list() if s["id"] == configured.id), {})
                failed.update(provider=configured.kind, camera_id=configured.id,
                              name=configured.name or configured.id,
                              sdk_available=state.get("sdk_available", False),
                              device_access=state.get("device_access"),
                              camera_detected=state.get("camera_detected"),
                              device_info=state.get("device_info", {}))
                if state.get("last_error"):
                    failed["message"] = state["last_error"]
        except Exception:
            pass
        return failed


def _load_calibration_file() -> dict[str, Any] | None:
    if not _CALIBRATION_PATH.exists():
        return None
    with _CALIBRATION_PATH.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return data if isinstance(data, dict) else None


def _roi_x_overlap_ratio(calibration: DeckCalibration, a: int, b: int) -> float:
    roi_a = calibration.get_roi(a)
    roi_b = calibration.get_roi(b)
    if roi_a is None or roi_b is None:
        return 0.0
    ax, _, aw, _ = roi_a.bounding_rect
    bx, _, bw, _ = roi_b.bounding_rect
    a1, a2 = ax, ax + aw
    b1, b2 = bx, bx + bw
    overlap = max(0, min(a2, b2) - max(a1, b1))
    min_width = max(1, min(aw, bw))
    return overlap / float(min_width)


def _occluding_slots(
    calibration: DeckCalibration,
    detection_report,
    expected_slots: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    occluded: dict[int, dict[str, Any]] = {}
    if detection_report is None:
        return occluded

    for slot in detection_report.slots:
        if not slot.occupied or slot.observed_class != "tip_box":
            continue
        expected_slot = expected_slots.get(slot.location) or {}
        expected_labware = expected_slot.get("expected_labware") or {}
        expected_name_lc = str(expected_labware.get("name") or "").lower()
        expected_is_tip_box = "tip box" in expected_name_lc or "tipbox" in expected_name_lc
        if expected_labware and not expected_is_tip_box:
            continue
        slot_depth = calibration.depth_baselines.get(slot.location)
        if slot_depth is None:
            continue

        for other_location, expected in expected_slots.items():
            if other_location == slot.location or expected.get("expected_labware") is not None:
                continue
            other_depth = calibration.depth_baselines.get(other_location)
            if other_depth is None or other_depth <= slot_depth + 40.0:
                continue
            overlap_ratio = _roi_x_overlap_ratio(calibration, slot.location, other_location)
            if overlap_ratio < 0.25:
                continue
            occluded[other_location] = {
                "by_location": slot.location,
                "overlap_ratio": overlap_ratio,
                "occluder_depth_mm": slot_depth,
                "blocked_depth_mm": other_depth,
            }
    return occluded


def _numeric_field(expected: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = expected.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _expected_family(expected: dict[str, Any] | None) -> str | None:
    if not expected:
        return None
    name_lc = str(expected.get("name") or "").lower()
    kind_lc = str(expected.get("kind") or expected.get("labware_type") or "").lower()
    base_lc = str(expected.get("base_class") or "").lower()
    if "tip box" in name_lc or "tipbox" in name_lc or kind_lc == "tip_box":
        return "tip_box"
    if kind_lc == "sbs_plate" or "plate" in kind_lc or "microplate" in base_lc:
        return "plate"
    return "labware"


def _match_expected_labware(expected: dict[str, Any], det_slot) -> dict[str, Any]:
    expected_name = str(expected.get("name") or "expected labware")
    family = _expected_family(expected)
    observed_height = float(det_slot.object_height_mm or 0.0)
    fill_ratio = float(det_slot.fill_ratio or 0.0)
    expected_height = _numeric_field(expected, "height_mm", "height")
    rows = _numeric_field(expected, "rows")
    cols = _numeric_field(expected, "cols")
    wells = _numeric_field(expected, "wells")

    score = float(det_slot.class_confidence or det_slot.confidence or 0.3)
    reason = "Matched expected labware using occupied ROI and labware metadata."
    display_class = det_slot.observed_class or family or "object"
    display_name = expected_name
    used_properties = ["name", "kind", "base_class"]

    if family == "tip_box":
        score = 0.9 if det_slot.observed_class == "tip_box" else max(0.2, score - 0.3)
        display_class = "tip_box"
        reason = "Matched expected tip box using occupied ROI and tip-box-specific catalog metadata."
        used_properties.extend(["height_mm", "tip_definition_id", "supported_tip_ids"])
    elif family == "plate":
        score = max(0.7, score)
        display_class = "plate"
        reason = "Matched expected plate using occupied ROI and plate metadata."
        used_properties.extend(["height_mm", "length_mm", "width_mm", "rows", "cols", "wells"])
        if wells and wells >= 384:
            score = min(0.95, score + 0.05)
        if rows and cols:
            score = min(0.97, score + 0.03)
        if fill_ratio > 0:
            score = min(0.97, score + min(fill_ratio, 0.25))
    else:
        score = max(0.65, score)
        display_class = family or display_class
        used_properties.extend(["height_mm", "length_mm", "width_mm"])

    if expected_height and observed_height:
        used_properties.append("height_mm")
        height_ratio = abs(observed_height - expected_height) / max(expected_height, 1.0)
        if family == "tip_box":
            if height_ratio < 0.8:
                score = min(0.98, score + 0.04)
            else:
                score = max(0.5, score - 0.1)
        else:
            # Side-view depth delta is not a direct physical height, so use this only as a weak prior.
            if height_ratio < 4.0:
                score = min(0.98, score + 0.02)

    model_3d = expected.get("model_3d")
    if model_3d:
        used_properties.append("model_3d")

    return {
        "name": display_name,
        "matched_name": display_name,
        "class": display_class,
        "matched_family": family or display_class,
        "confidence": round(min(score, 0.99), 3),
        "coarse_class": det_slot.observed_class,
        "expected_height_mm": expected_height,
        "expected_rows": rows,
        "expected_cols": cols,
        "expected_wells": wells,
        "expected_length_mm": _numeric_field(expected, "length_mm", "length"),
        "expected_width_mm": _numeric_field(expected, "width_mm", "width"),
        "model_3d": model_3d,
        "used_properties": sorted(set(prop for prop in used_properties if expected.get(prop) is not None or prop in {"name", "kind", "base_class", "model_3d"})),
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Verify logic
# ---------------------------------------------------------------------------

def _verify_scene(expected_scene: dict[str, Any]) -> dict[str, Any]:
    """Verify the deck against expected scene using camera + calibration."""
    calibration = load_calibration()
    baselines_ready = calibration is not None and len(calibration.depth_baselines) == 9

    slots = expected_scene.get("slots") or []
    expected_slot_map = {slot.get("location"): slot for slot in slots if slot.get("location") is not None}
    slot_reports: list[dict[str, Any]] = []

    # Detection runs on a live frame. With no depth camera attached the
    # service falls back to the saved reference photo so the page has
    # something to show; detecting on that photo would "verify" a picture of
    # the past. It is only analysed when a still image was asked for by name
    # (PYBRAVO_VISION_STATIC_IMAGE, for development), and even then the result
    # is marked as not live and cannot pass.
    detection_report = None
    live = False
    depth_required = False
    calibration_match = {"compatible": True, "reason": ""}
    if calibration and calibration.is_complete() and baselines_ready:
        try:
            source = _get_camera()
            depth_required = isinstance(source, _HubDepthCamera)
            live = not isinstance(source, StaticImageSource)
            if live or os.getenv("PYBRAVO_VISION_STATIC_IMAGE"):
                frame = source.capture()
                calibration_match = _calibration_match(calibration, _camera_identity(source, frame))
                if calibration_match["compatible"]:
                    if depth_required and not _depth_metrics(frame)["available"]:
                        raise RuntimeError("Configured depth camera has no valid depth measurements")
                    detection_report = detect_occupancy(frame, calibration)
        except Exception as e:
            logger.warning("Could not capture for verification: %s", e)

    occluded_slots = _occluding_slots(calibration, detection_report, expected_slot_map) if calibration and detection_report else {}

    for slot in slots:
        expected = slot.get("expected_labware")
        location = slot.get("location")
        occupied_expected = expected is not None
        expected_class = _expected_family(expected) if occupied_expected else None

        # Check detection results if available
        if detection_report and location:
            det_slot = detection_report.get_slot(location)
            if det_slot is not None and (not depth_required or det_slot.depth_delta_mm is not None):
                if occupied_expected:
                    if not det_slot.occupied:
                        status = "missing"
                        reason = "Expected labware, but depth did not detect an object in the calibrated ROI."
                    elif expected_class == "tip_box" and det_slot.observed_class and det_slot.observed_class != expected_class:
                        status = "mismatch"
                        reason = (
                            f"Observed class {det_slot.observed_class} does not match expected "
                            f"{expected_class}."
                        )
                    else:
                        matched = _match_expected_labware(expected, det_slot)
                        status = "present"
                        reason = matched["reason"]
                else:
                    occlusion = occluded_slots.get(location)
                    if occlusion is not None:
                        status = "occluded"
                        reason = (
                            f"View is occluded by detected tip_box in location {occlusion['by_location']} "
                            f"(horizontal overlap {occlusion['overlap_ratio']:.2f})."
                        )
                    elif det_slot.occupied:
                        status = "unexpected"
                        reason = (
                            f"Unexpected {det_slot.observed_class or 'object'} detected with height "
                            f"{(det_slot.object_height_mm or 0.0):.1f} mm."
                        )
                    else:
                        status = "empty_ok"
                        reason = "Detection result"
                slot_reports.append({
                    "location": location,
                    "status": status,
                    "confidence": det_slot.confidence,
                    "expected_labware": expected,
                    "expected_class": expected_class,
                    "observed_labware": (
                        {
                            **_match_expected_labware(expected, det_slot),
                            "fill_ratio": det_slot.fill_ratio,
                            "surface_flatness_mm": det_slot.surface_flatness_mm,
                        }
                        if occupied_expected and det_slot.occupied and expected is not None else
                        ({
                            "class": det_slot.observed_class,
                            "confidence": det_slot.class_confidence,
                            "fill_ratio": det_slot.fill_ratio,
                            "surface_flatness_mm": det_slot.surface_flatness_mm,
                        } if det_slot.observed_class else None)
                    ),
                    "depth_mm": det_slot.depth_median_mm,
                    "object_height_mm": det_slot.object_height_mm,
                    "reason": reason if det_slot.depth_delta_mm is not None else "Detection result",
                })
                continue

        # Nothing looked at this position. That is "unknown" whether or not
        # labware is expected there: reporting an unexamined empty position as
        # correct let an empty planned deck pass with no camera at all.
        slot_reports.append({
            "location": location,
            "status": "unknown",
            "confidence": 0.0,
            "expected_labware": expected,
            "expected_class": expected_class,
            "observed_labware": None,
            "reason": ("Camera verification not yet available" if occupied_expected
                       else "No camera check ran, so this position was not looked at"),
        })

    summary = {
        # A deck no live camera looked at has not passed.
        "pass": live and bool(detection_report) and all(s["status"] in ("present", "empty_ok") for s in slot_reports),
        "checked": live and bool(detection_report),
        "live": live,
        "status": ("calibration_mismatch" if not calibration_match["compatible"]
                   else "verified" if detection_report and live else "static_image" if detection_report
                   else "needs_baselines" if calibration and calibration.is_complete() and not baselines_ready
                   else "needs_review"),
        "calibrated": calibration is not None and calibration.is_complete(),
        "baselines_ready": baselines_ready,
        "calibration_match": calibration_match,
        "slot_count": len(slot_reports),
    }
    return {
        "summary": summary,
        "slots": slot_reports,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Run the camera hub for as long as the service is up."""
    try:
        configs = load_camera_configs()
    except (OSError, ValueError) as exc:
        logger.error("Camera list could not be read, starting with no cameras: %s", exc)
        configs = []
    hub = CameraHub(configs)
    hub_api.set_hub(hub)
    hub.start()
    logger.info("Camera hub started with %d camera(s)", len(configs))
    try:
        yield
    finally:
        hub.stop()
        hub_api.set_hub(None)


app = FastAPI(title="PyBravo Vision Service", version="0.3.0", lifespan=_lifespan)
app.include_router(hub_api.router)


@app.get("/status")
async def status() -> dict[str, Any]:
    live_camera = await asyncio.to_thread(_camera_status)
    calibration_file = _load_calibration_file()
    if isinstance(calibration_file, dict):
        calibration_file = dict(calibration_file)
        saved_camera = calibration_file.get("camera_status")
        if saved_camera is not None:
            calibration_file["saved_camera_status"] = saved_camera
        calibration_file["camera_status"] = live_camera
    deck_cal = load_calibration()
    match = _calibration_match(deck_cal, live_camera.get("identity"), require_identity=bool(live_camera.get("configured_depth")))
    return {
        "camera": live_camera,
        "calibration": {
            "file": calibration_file,
            "rois_defined": len(deck_cal.rois) if deck_cal else 0,
            "rois_complete": deck_cal.is_complete() if deck_cal else False,
            "baselines_defined": len(deck_cal.depth_baselines) if deck_cal else 0,
            "camera_match": match,
        },
    }


@app.get("/calibration")
async def calibration() -> dict[str, Any]:
    deck_cal = load_calibration()
    live_camera = await asyncio.to_thread(_camera_status)
    match = _calibration_match(deck_cal, live_camera.get("identity"), require_identity=bool(live_camera.get("configured_depth")))
    return {
        "calibrated": deck_cal is not None and deck_cal.is_complete() and match["compatible"],
        "calibration": deck_cal.to_dict() if deck_cal else None,
        "camera_match": match,
    }


@app.post("/calibration/run")
async def run_calibration(req: CalibrationRunRequest) -> dict[str, Any]:
    camera = await asyncio.to_thread(_camera_status)
    if (camera.get("configured_depth") or camera.get("provider")) and not camera.get("camera_available"):
        return JSONResponse({"ok": False, "message": camera.get("message") or "Depth camera unavailable"}, status_code=503)
    raw: dict[str, Any] = {}
    if _CALIBRATION_PATH.exists():
        with _CALIBRATION_PATH.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

    reference_image_path: str | None = None
    image_width = 0
    image_height = 0
    capture_message = "Calibration scaffold saved."
    identity = None
    if camera.get("camera_available"):
        try:
            source = _get_camera()
            frame = source.capture()
            identity = _camera_identity(source, frame)
            # A replacement sensor must not overwrite the previous reference image.
            if identity is not None:
                filename = "deck_reference_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f") + ".png"
                saved_path = save_reference_image(frame.color, filename=filename)
            else:
                saved_path = save_reference_image(frame.color)
            reference_image_path = str(saved_path)
            image_height, image_width = frame.color.shape[:2]
            capture_message = "Calibration scaffold saved and reference snapshot captured."
        except Exception as exc:
            logger.warning("Calibration snapshot capture failed: %s", exc)
            if camera.get("provider"):
                return JSONResponse({"ok": False, "message": f"Calibration snapshot failed: {exc}"}, status_code=503)
            capture_message = f"Calibration scaffold saved, but reference snapshot failed: {exc}"

    if identity is not None:
        previous = raw.get("vision_rois")
        if previous:
            history = list(raw.get("calibration_history") or [])
            history.append({"archived_at": datetime.now(timezone.utc).isoformat(), "vision_rois": previous})
            raw["calibration_history"] = history
        raw["vision_rois"] = DeckCalibration(
            image_width=image_width, image_height=image_height,
            reference_image_path=reference_image_path, camera_identity=identity,
        ).to_dict()
        capture_message = "New sensor calibration started. Mark the nine deck regions, then capture empty-deck baselines. Previous calibration is retained in the history."

    raw.update({
        "machine_id": req.machine_id,
        "notes": req.notes,
        "calibration_mode": "fiducials_plus_geometry",
        "camera_mount": "fixed_side_view",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "camera_status": camera,
        "transform_status": "pending_hardware_capture",
        "reference_image_path": reference_image_path,
        "image_width": image_width,
        "image_height": image_height,
    })

    _CALIBRATION_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _CALIBRATION_PATH.open("w", encoding="utf-8") as f:
        yaml.safe_dump(raw, f, sort_keys=False)

    return {
        "ok": True,
        "calibration": raw,
        "message": capture_message,
    }


@app.post("/calibration/capture_baselines")
async def api_capture_baselines(req: CaptureBaselineRequest) -> dict[str, Any]:
    """Capture depth baselines for the empty deck."""
    deck_cal = load_calibration()
    if deck_cal is None or not deck_cal.rois:
        return JSONResponse(
            {"ok": False, "message": "No ROI calibration found. Run the ROI calibration tool first."},
            status_code=400,
        )

    try:
        source = _get_camera()
        frame = source.capture()
    except Exception as e:
        return JSONResponse(
            {"ok": False, "message": f"Camera error: {e}"},
            status_code=503,
        )

    if frame.depth is None:
        return JSONResponse(
            {"ok": False, "message": "No depth data available (static image mode?)"},
            status_code=400,
        )

    match = _calibration_match(deck_cal, _camera_identity(source, frame))
    if not match["compatible"]:
        return JSONResponse({"ok": False, "message": match["reason"]}, status_code=409)

    deck_cal, baseline_results = capture_depth_baselines_with_diagnostics(frame, deck_cal)
    save_calibration(deck_cal)

    accepted_results = [result for result in baseline_results if result.accepted]
    skipped_results = [result for result in baseline_results if not result.accepted]

    if not accepted_results:
        return JSONResponse(
            {
                "ok": False,
                "message": "No valid depth samples were found inside the calibrated ROIs. Depth and RGB may not be aligned yet.",
                "results": [result.to_dict() for result in baseline_results],
            },
            status_code=400,
        )

    return {
        "ok": True,
        "baselines": {
            f"location_{loc}": round(val, 1)
            for loc, val in sorted(deck_cal.depth_baselines.items())
        },
        "results": [result.to_dict() for result in baseline_results],
        "message": f"Captured baselines for {len(accepted_results)} positions; skipped {len(skipped_results)}.",
    }


@app.post("/verify")
async def verify(req: VerifyRequest) -> dict[str, Any]:
    report = _verify_scene(req.expected_scene)
    return {
        "ok": True,
        "report": report,
    }


@app.get("/preview")
async def preview() -> Response:
    """Return a JPEG snapshot from the camera."""
    try:
        jpeg_bytes = _preview_payload()["rgb_jpeg"]
        return Response(content=jpeg_bytes, media_type="image/jpeg")
    except Exception as e:
        return JSONResponse(
            {"ok": False, "message": f"Preview unavailable: {e}"},
            status_code=503,
        )


@app.get("/preview/depth")
async def preview_depth() -> Response:
    """Return a colorized depth JPEG snapshot."""
    try:
        depth_jpeg = _preview_payload()["depth_jpeg"]
        if depth_jpeg is None:
            return JSONResponse(
                {"ok": False, "message": "No depth data available"},
                status_code=503,
            )
        return Response(content=depth_jpeg, media_type="image/jpeg")
    except Exception as e:
        return JSONResponse(
            {"ok": False, "message": f"Depth preview unavailable: {e}"},
            status_code=503,
        )


@app.get("/depth/point")
async def depth_point(x: int = Query(ge=0), y: int = Query(ge=0)) -> Response:
    """Measure a pixel in the latest aligned colour/depth pair, in camera coordinates."""
    try:
        camera = _get_camera()
        if not isinstance(camera, _HubDepthCamera) or not hasattr(camera.source, "deproject"):
            return JSONResponse({"ok": False, "message": "This camera does not expose calibrated 3D point measurements."}, status_code=400)
        frame = camera.capture()
        height, width = frame.color.shape[:2]
        if x >= width or y >= height:
            return JSONResponse({"ok": False, "message": "Pixel is outside the live image."}, status_code=400)
        measured = camera.source.deproject(x, y, frame=frame)
        return JSONResponse({
            "ok": True, "camera_id": camera.config.id, "pixel": [x, y],
            "point_mm": measured["point_mm"], "depth_mm": measured["depth_mm"],
            "coordinate_frame": measured["coordinate_frame"], "captured_at": measured["timestamp"],
            "native_depth_mm": measured.get("native_depth_mm", measured["depth_mm"]),
            "color_depth_mm": measured.get("color_depth_mm", measured["point_mm"]["z"]),
            "measurement_note": measured.get("measurement_note"),
            "message": "Measured from the latest live frame; camera coordinates are not robot deck coordinates.",
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=503)


@app.get("/preview/depth/native")
async def preview_native_depth() -> Response:
    """The full native depth sensor raster, without RGB calibration overlays."""
    try:
        payload = await asyncio.to_thread(_preview_payload)
        jpeg = payload.get("native_depth_jpeg")
        if jpeg is None:
            return JSONResponse({"ok": False, "message": "This camera has no native depth view. Use depth aligned to RGB."}, status_code=503)
        return Response(content=jpeg, media_type="image/jpeg", headers={
            "X-Capture-Timestamp": f"{payload['captured_at']:.9f}",
            "X-Frame-Number": str(payload["frame_number"]), "Cache-Control": "no-store",
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"Native depth preview unavailable: {exc}"}, status_code=503)


@app.get("/stream")
async def stream_preview() -> Response:
    return await _stream_response("rgb")


@app.get("/stream/depth")
async def stream_preview_depth() -> Response:
    """The depth preview as a stream. 503 when there is no depth picture, as with no depth camera."""
    return await _stream_response("depth")


@app.get("/stream/depth/native")
async def stream_preview_native_depth() -> Response:
    """Fresh native depth previews, using the same capture timestamps as RGB."""
    return await _stream_response("native_depth")


@app.get("/detect")
async def detect() -> dict[str, Any]:
    """Run occupancy detection on a live frame and return results."""
    deck_cal = load_calibration()
    if deck_cal is None or not deck_cal.rois:
        return JSONResponse(
            {"ok": False, "message": "No ROI calibration. Run calibrate_rois first."},
            status_code=400,
        )

    try:
        source = _get_camera()
        frame = source.capture()
    except Exception as e:
        return JSONResponse(
            {"ok": False, "message": f"Camera error: {e}"},
            status_code=503,
        )

    match = _calibration_match(deck_cal, _camera_identity(source, frame))
    if not match["compatible"]:
        return JSONResponse({"ok": False, "message": match["reason"]}, status_code=409)
    if isinstance(source, StaticImageSource):
        return JSONResponse({"ok": False, "message": "Live depth is required for deck occupancy."}, status_code=503)
    report = detect_occupancy(frame, deck_cal)
    if isinstance(source, _HubDepthCamera):
        missing = [s.location for s in report.slots if s.depth_delta_mm is None]
        if missing:
            return JSONResponse({"ok": False, "message": f"No usable depth in deck positions {missing}; RGB alone cannot verify occupancy."}, status_code=503)
    return {
        "ok": True,
        "report": report.to_dict(),
    }


def _listen_address() -> tuple[str, int]:
    """Where to listen: the host and port of ``PYBRAVO_VISION_SERVICE_URL``."""
    from urllib.parse import urlsplit

    url = urlsplit(os.getenv("PYBRAVO_VISION_SERVICE_URL") or "http://127.0.0.1:8101")
    return url.hostname or "127.0.0.1", url.port or 8101


def _request_camera_access() -> None:
    """Open each configured USB camera once from the main thread.

    macOS only asks for camera permission when the request comes from a
    program's main thread, and the cameras are read on worker threads. Asking
    here makes the permission prompt appear at startup.
    """
    import sys

    if sys.platform != "darwin":
        return
    try:
        configs = load_camera_configs()
    except (OSError, ValueError):
        return
    devices = sorted({int(c.options.get("device", 0)) for c in configs if c.kind == "uvc" and c.enabled})
    if not devices:
        return
    try:
        import cv2
    except ImportError:
        return
    for device in devices:
        capture = cv2.VideoCapture(device, cv2.CAP_AVFOUNDATION)
        opened = capture.isOpened()
        capture.release()
        if not opened:
            logger.warning(
                "USB video device %d could not be opened. Allow camera access for the program that "
                "started this service, then start it again.", device,
            )


def _exit_within(grace_s: float = 3.0) -> None:
    """Make sure the process is gone ``grace_s`` seconds from now, whatever is still running in it.

    Called once the service has stopped: the server no longer listens and
    the cameras are released. What is left is the interpreter's own exit,
    which waits, for ever if need be, for every thread that is not a daemon:
    one in the middle of a slow request to a camera, say. A service asked to
    stop must stop, or the next one started has to fight it for the cameras.

    The ordinary exit is left to run. Only if it has not finished in time is
    the process ended from here, with a line in the log naming what it was
    waiting for. The timer is a daemon thread, so an exit that does finish
    takes it along.

    This ends the whole process, so it is called only where the service is
    the whole process (the bottom of this file), never from ``main``, which
    a test or another program may call from inside its own process.
    """
    def expire() -> None:
        time.sleep(grace_s)
        waiting = [thread.name for thread in threading.enumerate()
                   if thread is not threading.main_thread() and not thread.daemon and thread.is_alive()]
        logger.warning("Still running %.0f s after stopping; exiting anyway. Waiting for: %s",
                       grace_s, ", ".join(waiting) or "nothing that can be named")
        logging.shutdown()
        os._exit(0)

    threading.Thread(target=expire, name="exit-timer", daemon=True).start()


def main(host: str | None = None, port: int | None = None) -> None:
    import uvicorn

    from pybravo.logging_config import configure_logging

    configure_logging()
    _request_camera_access()
    default_host, default_port = _listen_address()
    options: dict[str, Any] = {}
    if "timeout_graceful_shutdown" in inspect.signature(uvicorn.Config.__init__).parameters:
        # A video stream never ends by itself. Without a limit, a service asked
        # to stop while a page is watching waits for ever, still holding the
        # cameras, and a new service then has to fight it for them.
        options["timeout_graceful_shutdown"] = 3
    try:
        uvicorn.run(app, host=host or default_host, port=port or default_port, **options)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":  # pragma: no cover
    main()
    _exit_within()
