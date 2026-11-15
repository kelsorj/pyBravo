"""HTTP and WebSocket routes for the camera hub, mounted in the vision service.

Handlers read a camera's buffer and return. Anything that talks to a camera
(a still, a setting, discovery) runs on a worker thread, so one slow camera
cannot hold up the others.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from pybravo.vision import camera_calibration
from pybravo.vision.config import (
    camera_config_from_dict,
    load_camera_configs,
    save_camera_configs,
)
from pybravo.vision.discovery import discover_cameras
from pybravo.vision.frames import Frame, pack_frame_message
from pybravo.vision.hub import CameraHub
from pybravo.vision.mjpeg import format_part
from pybravo.vision.pose import PoseError
from pybravo.vision.sources import CameraError, CameraSource

logger = logging.getLogger(__name__)

router = APIRouter()

STREAM_BOUNDARY = b"pybravoframe"

_hub: CameraHub | None = None


def set_hub(hub: CameraHub | None) -> None:
    global _hub
    _hub = hub


def get_hub() -> CameraHub:
    global _hub
    if _hub is None:
        _hub = CameraHub()
    return _hub


class ControlRequest(BaseModel):
    var: str
    val: str


class DiscoverRequest(BaseModel):
    timeout_s: float = 1.5


def _source(camera_id: str) -> CameraSource:
    hub = get_hub()
    try:
        return hub.get(camera_id)
    except KeyError:
        if hub.knows(camera_id):
            raise HTTPException(status_code=503, detail=f"Camera {camera_id} is not running") from None
        raise HTTPException(status_code=404, detail=f"No camera named {camera_id}") from None


def _frame_response(frame: Frame, at: float | None = None) -> Response:
    headers = {
        "X-Frame-Seq": str(frame.seq),
        "X-Captured-At": f"{frame.captured_at:.6f}",
        "X-Received-At": f"{frame.received_at:.6f}",
        "Cache-Control": "no-store",
    }
    if at is not None:
        headers["X-Frame-Offset-Ms"] = f"{(frame.captured_at - at) * 1000.0:.0f}"
    return Response(content=frame.jpeg, media_type="image/jpeg", headers=headers)


def _persist() -> None:
    try:
        save_camera_configs(get_hub().configs())
    except OSError as exc:
        logger.warning("Could not save the camera list: %s", exc)
        raise HTTPException(status_code=500, detail=f"Could not save the camera list: {exc}") from exc


@router.get("/cameras")
async def list_cameras() -> dict[str, Any]:
    return {"cameras": get_hub().list()}


@router.get("/cameras/{camera_id}/status")
async def camera_status(camera_id: str) -> dict[str, Any]:
    return _source(camera_id).status()


@router.get("/cameras/{camera_id}/frame")
async def camera_frame(camera_id: str, at: float | None = None, wait_ms: int = 0,
                       max_stale_ms: int | None = None) -> Response:
    """A buffered frame: the newest, or the one nearest a moment in time.

    With ``at``, the first frame captured at or after that moment is
    preferred, waiting up to ``wait_ms`` for it; otherwise the nearest one
    is returned. ``max_stale_ms`` refuses a frame older than that, so a
    camera that has stopped does not pass off an old picture as current.
    """
    source = _source(camera_id)
    ring = source.ring
    deadline = time.monotonic() + max(0, wait_ms) / 1000.0
    while True:
        frame = ring.latest() if at is None else ring.first_after(at)
        if frame is not None or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.01)
    if frame is None and at is not None:
        frame = ring.nearest(at)
    if frame is None:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} has no frame yet")
    reference = at if at is not None else time.time()
    if max_stale_ms is not None and (reference - frame.captured_at) * 1000.0 > max_stale_ms:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} has no recent frame")
    return _frame_response(frame, at)


@router.get("/cameras/{camera_id}/clip")
async def camera_clip(camera_id: str, start: float, end: float, max_frames: int = 600) -> Response:
    """Buffered frames captured between two moments (host clock, seconds).

    The body is multipart, one JPEG per part with ``X-Seq`` and
    ``X-Timestamp``, oldest first. Only frames still in the buffer can be
    returned, so ask soon after the moment of interest. More than
    ``max_frames`` are thinned evenly.
    """
    source = _source(camera_id)
    if end < start or end - start > 120.0:
        raise HTTPException(status_code=400, detail="A clip is at most 120 seconds, and ends after it starts")
    frames = source.ring.window(start, end)
    limit = max(1, min(int(max_frames), 2000))
    if len(frames) > limit:
        step = len(frames) / limit
        frames = [frames[int(index * step)] for index in range(limit)]
    body = b"".join(
        format_part(frame.jpeg, STREAM_BOUNDARY, {"X-Seq": str(frame.seq), "X-Timestamp": f"{frame.captured_at:.6f}"})
        for frame in frames
    )
    return Response(content=body, media_type="multipart/mixed;boundary=" + STREAM_BOUNDARY.decode(),
                    headers={"X-Frame-Count": str(len(frames)), "Cache-Control": "no-store"})


@router.get("/cameras/{camera_id}/still")
async def camera_still(camera_id: str, framesize: str | None = None) -> Response:
    """One picture taken now, at a larger size if the camera supports it."""
    source = _source(camera_id)
    try:
        frame = await asyncio.to_thread(source.still, framesize=framesize)
    except CameraError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _frame_response(frame)


async def frame_updates(source: CameraSource, fps: float | None = None):
    """Yield each new frame from a camera's buffer, newest wins, forever."""
    last_seq: int | None = None
    interval = 1.0 / fps if fps and fps > 0 else 0.0
    while True:
        started = time.monotonic()
        frame = await asyncio.to_thread(source.ring.wait_newer, last_seq, 1.0)
        if frame is None:
            continue
        last_seq = frame.seq
        yield frame
        spare = interval - (time.monotonic() - started)
        if spare > 0:
            await asyncio.sleep(spare)


@router.get("/cameras/{camera_id}/stream")
async def camera_stream(camera_id: str, fps: float | None = None) -> StreamingResponse:
    source = _source(camera_id)

    async def parts():
        async for frame in frame_updates(source, fps):
            yield format_part(frame.jpeg, STREAM_BOUNDARY, {"X-Seq": str(frame.seq),
                                                            "X-Timestamp": f"{frame.captured_at:.6f}"})

    return StreamingResponse(parts(), media_type="multipart/x-mixed-replace;boundary=" + STREAM_BOUNDARY.decode())


@router.websocket("/cameras/{camera_id}/ws")
async def camera_socket(websocket: WebSocket, camera_id: str, fps: float | None = None) -> None:
    """Frames as binary messages; see ``pack_frame_message``."""
    try:
        source = _source(camera_id)
    except HTTPException as exc:
        await websocket.close(code=4404 if exc.status_code == 404 else 4503, reason=str(exc.detail))
        return
    await websocket.accept()
    try:
        async for frame in frame_updates(source, fps):
            await websocket.send_bytes(pack_frame_message(frame))
    except (WebSocketDisconnect, RuntimeError):
        pass


def _known_camera(camera_id: str) -> None:
    if not get_hub().knows(camera_id):
        raise HTTPException(status_code=404, detail=f"No camera named {camera_id}")


@router.get("/cameras/{camera_id}/calibration")
async def camera_calibration_get(camera_id: str) -> dict[str, Any]:
    """The camera's solved position, if it has one."""
    _known_camera(camera_id)
    record = await asyncio.to_thread(camera_calibration.load, camera_id)
    return {"camera": camera_id, "calibrated": record is not None, "calibration": record}


@router.post("/cameras/{camera_id}/calibration/solve")
async def camera_calibration_solve(camera_id: str, request: dict[str, Any]) -> dict[str, Any]:
    """Fit a camera to known points without saving anything, to see how well it fits."""
    _known_camera(camera_id)
    try:
        solution, points = await asyncio.to_thread(camera_calibration.solve_from_request, request)
    except PoseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"camera": camera_id, "calibration": camera_calibration.calibration_record(solution, points)}


@router.put("/cameras/{camera_id}/calibration")
async def camera_calibration_save(camera_id: str, request: dict[str, Any]) -> dict[str, Any]:
    """Fit a camera to known points and keep the result. A poor fit is refused."""
    _known_camera(camera_id)
    try:
        solution, points = await asyncio.to_thread(camera_calibration.solve_from_request, request)
        record = await asyncio.to_thread(camera_calibration.save, camera_id, solution, points)
    except PoseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the calibration: {exc}") from exc
    return {"camera": camera_id, "calibrated": True, "calibration": record}


@router.delete("/cameras/{camera_id}/calibration")
async def camera_calibration_delete(camera_id: str) -> dict[str, Any]:
    _known_camera(camera_id)
    try:
        removed = await asyncio.to_thread(camera_calibration.delete, camera_id)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not change the calibration file: {exc}") from exc
    return {"camera": camera_id, "calibrated": False, "removed": removed}


@router.post("/cameras/{camera_id}/control")
async def camera_control(camera_id: str, request: ControlRequest) -> dict[str, Any]:
    source = _source(camera_id)
    try:
        return {"ok": True, "camera": await asyncio.to_thread(source.control, request.var, request.val)}
    except CameraError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/cameras/discover")
async def cameras_discover(request: DiscoverRequest | None = None) -> dict[str, Any]:
    """Network cameras that answer the discovery broadcast right now."""
    timeout_s = min(max((request or DiscoverRequest()).timeout_s, 0.2), 10.0)
    found = await asyncio.to_thread(discover_cameras, timeout_s)
    configured = {
        str(config.options.get("url", "")).rstrip("/"): config.id
        for config in get_hub().configs() if config.kind == "mjpeg_http"
    }
    for camera in found:
        camera["configured_as"] = configured.get(str(camera.get("base_url", "")).rstrip("/"))
    return {"cameras": found}


@router.post("/cameras")
async def camera_add(config: dict[str, Any]) -> dict[str, Any]:
    """Add a camera, or replace the one with the same id, and remember it."""
    try:
        parsed = camera_config_from_dict(config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await asyncio.to_thread(get_hub().add, parsed)
    _persist()
    return {"ok": True, "cameras": get_hub().list()}


@router.delete("/cameras/{camera_id}")
async def camera_remove(camera_id: str) -> dict[str, Any]:
    removed = await asyncio.to_thread(get_hub().remove, camera_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"No camera named {camera_id}")
    _persist()
    return {"ok": True, "cameras": get_hub().list()}


@router.post("/cameras/reload")
async def cameras_reload() -> dict[str, Any]:
    """Read the camera list from disk again."""
    try:
        configs = load_camera_configs()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await asyncio.to_thread(get_hub().set_configs, configs)
    return {"ok": True, "cameras": get_hub().list()}
