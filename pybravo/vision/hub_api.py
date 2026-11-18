"""HTTP and WebSocket routes for the camera hub, mounted in the vision service.

Handlers read a camera's buffer and return. Anything that talks to a camera
(a still, a setting, discovery) runs on a worker thread, so one slow camera
cannot hold up the others.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import time
from functools import partial
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from pybravo.vision import baselines, camera_calibration, card_reader, checks, deck_cards, tip_view, tip_view_store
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


def _femto_source(camera_id: str):
    source = _source(camera_id)
    if source.kind != "femto_bridge":
        raise HTTPException(status_code=400, detail="This camera does not use the local Femto bridge")
    return source


@router.get("/cameras/{camera_id}/femto/status")
async def femto_status(camera_id: str) -> dict:
    try:
        return await asyncio.to_thread(_femto_source(camera_id).bridge_status)
    except CameraError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/cameras/{camera_id}/femto/calibration")
async def femto_calibration(camera_id: str, run_id: str | None = None) -> dict:
    try:
        return await asyncio.to_thread(_femto_source(camera_id).bridge_calibration, run_id=run_id)
    except CameraError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/cameras/{camera_id}/femto/calibration")
async def femto_calibration_run(camera_id: str) -> dict:
    try:
        return await asyncio.to_thread(_femto_source(camera_id).bridge_calibration, run=True)
    except CameraError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/cameras/{camera_id}/depth/native/frame")
async def camera_native_depth_frame(camera_id: str) -> Response:
    try:
        jpeg, captured_at, sequence, stream_id = await asyncio.to_thread(_femto_source(camera_id).native_depth_packet)
        return Response(jpeg, media_type="image/jpeg", headers={
            "Cache-Control": "no-store", "X-Captured-At": f"{captured_at:.6f}",
            "X-Depth-Sequence": str(sequence),
            "X-Depth-Stream-Id": stream_id or '',
            "X-Depth-Aligned-To-Color": "false", "X-Depth-Units": "mm",
        })
    except CameraError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get('/cameras/{camera_id}/depth/registered/frame')
async def femto_registered_rgb(camera_id: str) -> Response:
    try:
        data = await asyncio.to_thread(_femto_source(camera_id).registered_rgb_jpeg)
        return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})
    except CameraError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get('/cameras/{camera_id}/femto/point')
async def femto_depth_point(camera_id: str, x: int, y: int, sequence: int, stream_id: str | None = None) -> dict:
    try:
        return await asyncio.to_thread(_femto_source(camera_id).bridge_point, x, y, sequence, stream_id)
    except CameraError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get('/cameras/{camera_id}/femto/calibration/image')
async def femto_review_image(camera_id: str, run_id: str) -> Response:
    try:
        data = await asyncio.to_thread(_femto_source(camera_id).calibration_review_image, run_id)
        return Response(data, media_type='image/png', headers={'Cache-Control': 'no-store'})
    except CameraError as exc:
        raise HTTPException(503, str(exc)) from exc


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


def _card_corners(request: dict[str, Any]) -> dict[int, list[float]]:
    """Where each card's A1 corner is, from a request body. Anything that is not a place is refused."""
    given = request.get("cards")
    if not isinstance(given, dict) or not given:
        raise HTTPException(status_code=400, detail="Say where a card on each deck position lies")
    corners: dict[int, list[float]] = {}
    for key, value in given.items():
        try:
            position, corner = int(key), [float(part) for part in value]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"The place given for card {key!r} is not three numbers") from None
        if position not in deck_cards.POSITIONS or len(corner) != 3 or not all(math.isfinite(part) for part in corner):
            raise HTTPException(status_code=400, detail=f"The place given for card {key!r} is not usable")
        corners[position] = corner
    return corners


async def _with_larger_picture(camera_id: str, markers: list[dict[str, Any]], mirrored: bool,
                               size: tuple[int, int]) -> tuple[list[dict[str, Any]], str]:
    """Read the cards in the camera's largest still as well, if it has one, and add what that gives.

    Taking the still pauses a network camera's stream for about a second.
    Anything that goes wrong leaves the markers as they were, with a sentence saying why.
    """
    source = _source(camera_id)
    if not source.largest_still:
        return markers, ""
    try:
        frame = await asyncio.to_thread(partial(source.still, framesize=source.largest_still))
    except CameraError as exc:
        return markers, f"A larger picture could not be taken, so only the live picture was read: {exc}"
    image = await asyncio.to_thread(checks.decode, frame.jpeg)
    if image is None or image.shape[1] <= size[0]:
        return markers, ""
    larger = await asyncio.to_thread(card_reader.read_markers, image)
    if markers and larger["markers"] and larger["mirrored"] != mirrored:
        return markers, "The camera's larger picture is the other way round from its live picture, so it was not used."
    return card_reader.add_larger_picture(markers, size, larger["markers"], (image.shape[1], image.shape[0]))


@router.post("/cameras/{camera_id}/calibration/cards")
async def camera_calibration_from_cards(camera_id: str, request: dict[str, Any]) -> dict[str, Any]:
    """Read the printed deck cards in the camera's picture and place the camera from them. Saves nothing.

    ``cards`` gives the A1 corner of a card seated on each deck position, in
    machine millimetres with Z up. ``at`` picks the buffered picture nearest
    that moment, so the cards are read in the picture a person is looking at;
    without it the newest picture is used. A camera that can take a larger
    still of the same view is asked for one, and markers too small to read in
    the live picture are read there (``larger_picture: false`` skips this; it
    pauses a network camera's stream for about a second). Everything is given
    in the live picture's pixels. The answer lists every marker
    read, the cards used and left out, the points for a later save, and the
    fit, which is null when the cards cannot place the camera.
    """
    corners = _card_corners(request)
    at, hint = request.get("at"), request.get("focal_hint_px")
    if at is None:
        frame = _fresh_frame(camera_id, 5000)
    else:
        try:
            moment = float(at)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="The moment given is not a time") from None
        frame = _source(camera_id).ring.nearest(moment)
        if frame is None or abs(frame.captured_at - moment) > 2.0:
            raise HTTPException(status_code=503, detail=f"Camera {camera_id} no longer has that picture; take it again")
    image = await asyncio.to_thread(checks.decode, frame.jpeg)
    if image is None:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} sent a picture that could not be read")
    height, width = image.shape[:2]
    try:
        read = await asyncio.to_thread(card_reader.read_markers, image)
        markers, larger_note = read["markers"], ""
        if request.get("larger_picture", True):
            markers, larger_note = await _with_larger_picture(camera_id, markers, read["mirrored"], (width, height))
        result = await asyncio.to_thread(card_reader.solve_from_cards, markers, corners, width, height,
                                         float(hint) if hint else None)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    read["markers"] = markers
    if larger_note:
        result["messages"].insert(0, larger_note)
    solution = result["solution"]
    # "Could be out by any amount" is not a number JSON can carry: it goes as null.
    steadiness = result["steadiness"] and {key: value if math.isfinite(value) else None
                                           for key, value in result["steadiness"].items()}
    return {
        "camera": camera_id, "width": width, "height": height, "captured_at": frame.captured_at,
        "mirrored_picture": read["mirrored"], "markers": read["markers"],
        "cards": result["cards"], "standing": result["standing"], "points": result["points"],
        "calibration": camera_calibration.calibration_record(solution, result["points"]) if solution else None,
        "steadiness": steadiness, "problem": result["problem"], "messages": result["messages"],
    }


@router.delete("/cameras/{camera_id}/calibration")
async def camera_calibration_delete(camera_id: str) -> dict[str, Any]:
    _known_camera(camera_id)
    try:
        removed = await asyncio.to_thread(camera_calibration.delete, camera_id)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not change the calibration file: {exc}") from exc
    return {"camera": camera_id, "calibrated": False, "removed": removed}


# -- the tips, straightened ----------------------------------------------------

# A view found in one of a camera's pictures is used on another only if the tip ends are within this
# of where it says, in millimetres.
TIP_VIEW_AGREES_MM = 0.2


def _tips_described(request: dict[str, Any]) -> tuple[int, float]:
    """How many tips are in the row and how far apart, from a request."""
    try:
        count, pitch_mm = int(request.get("count") or 0), float(request.get("pitch_mm") or 0.0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="The number of tips and their spacing must be numbers") from None
    if not 3 <= count <= 48:
        raise HTTPException(status_code=400, detail="The number of tips in the row must be between 3 and 48")
    if not 1.0 <= pitch_mm <= 40.0:
        raise HTTPException(status_code=400, detail="The spacing of the tips must be between 1 and 40 mm")
    return count, pitch_mm


def _focal_for(camera_id: str, width: int) -> float | None:
    """The camera's focal length in pixels of a picture this wide, when its position has been solved."""
    model = (camera_calibration.load(camera_id) or {}).get("model") or {}
    try:
        return float(model["focal_px"]) * width / float(model["width"])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def _kind_of_tip(tip_id: Any) -> str:
    try:
        return tip_view_store.tip_name(tip_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _saved_tip_view(camera_id: str, kind: str) -> dict[str, Any]:
    """What is saved for a camera: its view of one kind of tip, and the kinds it has a view for."""
    return {"camera": camera_id, "tip_id": kind, "tip_view": await asyncio.to_thread(tip_view_store.load, camera_id, kind),
            "saved_for": await asyncio.to_thread(tip_view_store.saved_for, camera_id)}


@router.get("/cameras/{camera_id}/tip-view")
async def camera_tip_view_get(camera_id: str, tip_id: str | None = None) -> dict[str, Any]:
    """The camera's saved view of one kind of tip, or null, and the kinds of tip it has a view for.

    A camera has a view for each kind of tip it has been shown: a longer tip
    ends somewhere else in the picture. ``tip_id`` is the tip's id in the tip
    list; left out, it is the view kept for tips whose kind was not said.
    """
    _known_camera(camera_id)
    return await _saved_tip_view(camera_id, _kind_of_tip(tip_id))


@router.post("/cameras/{camera_id}/tip-view")
async def camera_tip_view_find(camera_id: str, request: dict[str, Any]) -> dict[str, Any]:
    """Find the row of tips in the camera's picture and keep the transform that straightens it.

    ``count`` is the number of tips in the row facing the camera and
    ``pitch_mm`` the distance between neighbours. The whole row has to be in
    the picture; a plain dark or pale card behind the tips makes the result
    exact. A camera that can take a larger still of the same view is asked
    for one and the tips are found there, for a finer picture
    (``larger_picture: false`` skips this; it pauses a network camera's
    stream for about a second). ``save: false`` finds without keeping.
    ``tip_id`` says which kind of tip is on the head, and the view is kept
    for that kind. Nothing about the tip's shape or size is needed: any tip
    that narrows towards its end is found.

    Nothing moves. ``found`` is false, with ``problem`` saying why, when no
    such row of tips can be made out; whatever was saved before is then left
    as it was.
    """
    count, pitch_mm = _tips_described(request)
    kind = _kind_of_tip(request.get("tip_id"))
    source = _source(camera_id)
    frame = _fresh_frame(camera_id, 5000)
    live = await asyncio.to_thread(checks.decode, frame.jpeg)
    if live is None:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} sent a picture that could not be read")
    messages: list[str] = []
    pictures: list[tuple[str, Any]] = []
    if request.get("larger_picture", True) and source.largest_still:
        try:
            still = await asyncio.to_thread(partial(source.still, framesize=source.largest_still))
            larger = await asyncio.to_thread(checks.decode, still.jpeg)
            if larger is not None and larger.shape[1] > live.shape[1]:
                pictures.append(("the camera's larger still", larger))
        except CameraError as exc:
            messages.append(f"A larger picture could not be taken, so the tips were looked for in the live picture: {exc}")
    pictures.append(("the live picture", live))

    view, found_in, problem = None, "", ""
    for name, picture in pictures:
        try:
            candidate = await asyncio.to_thread(tip_view.tip_view, picture, count, pitch_mm,
                                                _focal_for(camera_id, picture.shape[1]))
            if picture is not live:
                # It is the live picture that will be straightened. The still has to be the same view of it.
                off = await asyncio.to_thread(tip_view.ends_off_row, live, candidate)
                if off is None or off > TIP_VIEW_AGREES_MM:
                    messages.append("The camera's larger still does not line up with its live picture, so the tips "
                                    "were found in the live picture.")
                    continue
        except tip_view.TipViewError as exc:
            problem = problem or str(exc)
            continue
        view, found_in = candidate, name
        break
    if view is None:
        return {**await _saved_tip_view(camera_id, kind), "found": False, "saved": False, "problem": problem,
                "messages": messages}
    record = {"view": view.to_dict(), "tip_id": kind, "count": count, "pitch_mm": pitch_mm, "found_in": found_in}
    kept = request.get("save", True) is not False
    if kept:
        try:
            record = await asyncio.to_thread(tip_view_store.save, camera_id, view, pitch_mm, found_in, kind)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not save the tip view: {exc}") from exc
    return {**await _saved_tip_view(camera_id, kind), "tip_view": record, "found": True, "saved": kept, "problem": "",
            "messages": messages + list(view.notes)}


@router.delete("/cameras/{camera_id}/tip-view")
async def camera_tip_view_delete(camera_id: str, tip_id: str | None = None) -> dict[str, Any]:
    """Forget the camera's view of one kind of tip. Its views of other kinds are kept."""
    _known_camera(camera_id)
    kind = _kind_of_tip(tip_id)
    try:
        removed = await asyncio.to_thread(tip_view_store.delete, camera_id, kind)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not change the tip view file: {exc}") from exc
    return {**await _saved_tip_view(camera_id, kind), "removed": removed}


def _straight_jpeg(jpeg: bytes, view: tip_view.TipView, lines: bool) -> bytes | None:
    image = checks.decode(jpeg)
    if image is None:
        return None
    straight = tip_view.straighten(image, view)
    return tip_view.as_jpeg(tip_view.marked(straight, view) if lines else straight)


@router.get("/cameras/{camera_id}/tip-view/frame")
async def camera_tip_view_frame(camera_id: str, lines: bool = False, tip_id: str | None = None) -> Response:
    """The camera's newest picture, straightened by its saved view of one kind of tip.

    Every tip is an upright strip and a row of pixels is one height above
    the tip ends in all of them. ``lines`` marks the row the ends are on and
    each tip's column. The scale and the end row are in the saved view.
    """
    _known_camera(camera_id)
    kind = _kind_of_tip(tip_id)
    view = tip_view_store.view_of(await asyncio.to_thread(tip_view_store.load, camera_id, kind))
    if view is None:
        raise HTTPException(status_code=404, detail=f"Camera {camera_id} has no tip view for these tips; find the tips first")
    frame = _fresh_frame(camera_id, 5000)
    try:
        jpeg = await asyncio.to_thread(_straight_jpeg, frame.jpeg, view, lines)
    except tip_view.TipViewError as exc:
        raise HTTPException(status_code=409, detail=f"{exc}. Find the tips again.") from exc
    if jpeg is None:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} sent a picture that could not be read")
    return Response(content=jpeg, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Frame-Seq": str(frame.seq),
                             "X-Captured-At": f"{frame.captured_at:.6f}", "X-Received-At": f"{frame.received_at:.6f}"})


# -- reference pictures and checks ---------------------------------------------


def _fresh_frame(camera_id: str, max_stale_ms: int) -> Frame:
    """The camera's newest frame, refused if it is old: a stopped camera must not pass for a live one."""
    frame = _source(camera_id).ring.latest()
    if frame is None:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} has no picture yet")
    if (time.time() - frame.captured_at) * 1000.0 > max_stale_ms:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} has no recent picture")
    return frame


def _calibration_time(camera_id: str) -> float | None:
    record = camera_calibration.load(camera_id)
    return float(record["saved_at"]) if record and record.get("saved_at") else None


@router.get("/cameras/{camera_id}/baseline")
async def camera_baseline_get(camera_id: str, name: str = baselines.EMPTY_DECK) -> dict[str, Any]:
    """Whether the camera has a reference picture, and whether it still matches the camera's position."""
    _known_camera(camera_id)
    try:
        return await asyncio.to_thread(baselines.describe, camera_id, name, _calibration_time(camera_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cameras/{camera_id}/baseline/image")
async def camera_baseline_image(camera_id: str, name: str = baselines.EMPTY_DECK) -> Response:
    _known_camera(camera_id)
    try:
        found = await asyncio.to_thread(baselines.load, camera_id, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if found is None:
        raise HTTPException(status_code=404, detail=f"Camera {camera_id} has no {name} reference")
    return Response(content=found[1], media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/cameras/{camera_id}/baseline")
async def camera_baseline_capture(camera_id: str, request: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep the camera's current picture as a reference. The deck must be as the name says: empty."""
    name = str((request or {}).get("name") or baselines.EMPTY_DECK)
    frame = _fresh_frame(camera_id, 3000)
    image = await asyncio.to_thread(checks.decode, frame.jpeg)
    if image is None:
        raise HTTPException(status_code=503, detail=f"Camera {camera_id} sent a picture that could not be read")
    try:
        meta = await asyncio.to_thread(
            partial(baselines.save, camera_id, name, frame.jpeg, width=image.shape[1], height=image.shape[0],
                    captured_at=frame.captured_at, calibration_saved_at=_calibration_time(camera_id)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the reference: {exc}") from exc
    return {**meta, "exists": True, "stale": False}


@router.delete("/cameras/{camera_id}/baseline")
async def camera_baseline_delete(camera_id: str, name: str = baselines.EMPTY_DECK) -> dict[str, Any]:
    _known_camera(camera_id)
    try:
        removed = await asyncio.to_thread(baselines.delete, camera_id, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"camera": camera_id, "name": name, "exists": False, "removed": removed}


def _deck_check_for(camera_id: str, request: dict[str, Any], max_stale_ms: int) -> dict[str, Any]:
    """One camera's part in a deck check: its findings, or why it could give none."""
    report: dict[str, Any] = {"camera": camera_id, "usable": False, "reason": "", "findings": []}
    calibration = camera_calibration.load(camera_id)
    if calibration is None:
        report["reason"] = "its position has not been solved"
        return report
    reference = baselines.load(camera_id, baselines.EMPTY_DECK)
    if reference is None:
        report["reason"] = "it has no picture of the empty deck"
        return report
    if baselines.is_stale(reference[0], calibration.get("saved_at")):
        report["reason"] = "its picture of the empty deck is older than its solved position; take it again"
        return report
    try:
        frame = _fresh_frame(camera_id, max_stale_ms)
    except HTTPException as exc:
        report["reason"] = str(exc.detail)
        return report
    reference_image, current = checks.decode(reference[1]), checks.decode(frame.jpeg)
    if reference_image is None or current is None:
        report["reason"] = "a picture could not be read"
        return report
    current, _, problem = checks.steady(reference_image, current)
    if problem:
        report["reason"] = "it has moved since its picture of the empty deck was taken; solve its position and take the picture again"
        return report
    report.update(usable=True, frame_seq=frame.seq, captured_at=frame.captured_at)
    report["findings"] = checks.check_deck(
        camera=camera_id, matrix=calibration["model"]["matrix"], reference=reference_image, current=current,
        locations=list(request.get("locations") or []), exclude_boxes=list(request.get("exclude_boxes") or []))
    return report


@router.post("/checks/deck")
async def check_deck(request: dict[str, Any]) -> dict[str, Any]:
    """Compare the deck in view with what is expected, position by position.

    Body: ``{"locations": [{"location", "expected_occupied", "label", "region": {"lower_mm", "upper_mm"}}],
    "exclude_boxes": [...], "cameras": [...], "max_stale_ms": 2000}``. Every camera that has a solved
    position, a current picture and an up-to-date picture of the empty deck takes part. A position no
    camera can judge comes back ``unknown``; this never reports a pass it did not see.
    """
    hub = get_hub()
    wanted = request.get("cameras")
    cameras = [config.id for config in hub.configs() if config.enabled and (not wanted or config.id in wanted)]
    max_stale_ms = int(request.get("max_stale_ms") or 2000)
    reports = [await asyncio.to_thread(_deck_check_for, camera_id, request, max_stale_ms) for camera_id in cameras]
    usable = [report for report in reports if report["usable"]]
    findings = checks.combine_findings([report["findings"] for report in usable])
    seen = {finding["target"] for finding in findings}
    for entry in request.get("locations") or []:
        target = f"deck/{entry.get('location')}"
        if target not in seen:
            findings.append({
                "check": "deck_occupancy", "target": target, "location": entry.get("location"), "camera": None,
                "cameras": [], "expected": "occupied" if entry.get("expected_occupied") else "empty",
                "expected_label": entry.get("label") or "", "observed": "unknown", "verdict": "unknown",
                "confidence": 0.0, "change": None, "region_px": [],
                "reason": "no camera could check it" if reports else "no camera is set up",
            })
    return {
        "checked_at": time.time(),
        "findings": findings,
        "cameras": [{key: value for key, value in report.items() if key != "findings"} for report in reports],
    }


def _region_check_for(camera_id: str, request: dict[str, Any], max_stale_ms: int) -> dict[str, Any]:
    """One camera's part in a region check."""
    report: dict[str, Any] = {"camera": camera_id, "usable": False, "reason": "", "findings": []}
    calibration = camera_calibration.load(camera_id)
    if calibration is None:
        report["reason"] = "its position has not been solved"
        return report
    try:
        frame = _fresh_frame(camera_id, max_stale_ms)
    except HTTPException as exc:
        report["reason"] = str(exc.detail)
        return report
    reference_at = float(request["reference_at"])
    earlier = _source(camera_id).ring.nearest(reference_at)
    if earlier is None or abs(earlier.captured_at - reference_at) > 1.0:
        # Buffers hold about half a minute. A step longer than that has no "before" to compare with.
        report["reason"] = "the picture from before the step is no longer held"
        return report
    if earlier.seq == frame.seq:
        report["reason"] = "no new picture since before the step"
        return report
    reference_image, current = checks.decode(earlier.jpeg), checks.decode(frame.jpeg)
    if reference_image is None or current is None:
        report["reason"] = "a picture could not be read"
        return report
    current, _, problem = checks.steady(reference_image, current)
    if problem:
        report["reason"] = "it moved during the step, so before and after cannot be compared"
        return report
    report.update(usable=True, frame_seq=frame.seq, captured_at=frame.captured_at,
                  reference_captured_at=earlier.captured_at)
    report["findings"] = [checks.check_region(
        camera=camera_id, matrix=calibration["model"]["matrix"], reference=reference_image, current=current,
        region=request["region"], expected=str(request.get("expected") or "present"),
        check=str(request.get("check") or "region"), target=str(request.get("target") or "region"),
        label=str(request.get("label") or ""), exclude_boxes=list(request.get("exclude_boxes") or []),
        reference_exclude_boxes=list(request.get("reference_exclude_boxes") or []))]
    return report


@router.post("/checks/region")
async def check_region(request: dict[str, Any]) -> dict[str, Any]:
    """Whether something is now in a region of space that was clear at an earlier moment.

    Body: ``{"region": {"lower_mm", "upper_mm"}, "reference_at": <seconds>, "expected": "present" | "absent",
    "check", "target", "label", "exclude_boxes", "reference_exclude_boxes", "cameras", "max_stale_ms"}``.
    Each camera compares its current picture with the one it took nearest ``reference_at``. Used after a
    step, with the moment the step began: tips that should now be on the head, or should have gone.
    """
    try:
        region = request["region"]
        float(request["reference_at"])
        if len(region["lower_mm"]) != 3 or len(region["upper_mm"]) != 3:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="A region and the earlier moment to compare with are needed") from None
    hub = get_hub()
    wanted = request.get("cameras")
    cameras = [config.id for config in hub.configs() if config.enabled and (not wanted or config.id in wanted)]
    max_stale_ms = int(request.get("max_stale_ms") or 2000)
    reports = [await asyncio.to_thread(_region_check_for, camera_id, request, max_stale_ms) for camera_id in cameras]
    findings = checks.combine_findings([report["findings"] for report in reports if report["usable"]])
    if not findings:
        findings = [{
            "check": str(request.get("check") or "region"), "target": str(request.get("target") or "region"),
            "camera": None, "cameras": [], "expected": str(request.get("expected") or "present"),
            "expected_label": str(request.get("label") or ""), "observed": "unknown", "verdict": "unknown",
            "confidence": 0.0, "change": None, "region_px": [],
            "reason": "no camera could check it" if reports else "no camera is set up",
        }]
    return {
        "checked_at": time.time(),
        "findings": findings,
        "cameras": [{key: value for key, value in report.items() if key != "findings"} for report in reports],
    }


def _tip_columns_for(camera_id: str, request: dict[str, Any], max_stale_ms: int) -> dict[str, Any]:
    report: dict[str, Any] = {"camera": camera_id, "usable": False, "reason": "", "findings": []}
    calibration = camera_calibration.load(camera_id)
    if calibration is None:
        report["reason"] = "its position has not been solved"
        return report
    try:
        frame = _fresh_frame(camera_id, max_stale_ms)
    except HTTPException as exc:
        report["reason"] = str(exc.detail)
        return report
    current = checks.decode(frame.jpeg)
    if current is None:
        report["reason"] = "a picture could not be read"
        return report
    report.update(usable=True, frame_seq=frame.seq, captured_at=frame.captured_at)
    report["findings"] = [checks.check_tip_columns(
        camera=camera_id, matrix=calibration["model"]["matrix"], current=current,
        columns=list(request.get("columns") or []), exclude_boxes=list(request.get("exclude_boxes") or []))]
    return report


@router.post("/checks/tip-columns")
async def check_tip_columns(request: dict[str, Any]) -> dict[str, Any]:
    """Whether every column of tips on the head looks like its neighbours.

    Body: ``{"columns": [{"index", "lower_mm", "upper_mm"}], "exclude_boxes", "cameras", "max_stale_ms"}``.
    For after an aspirate or a dispense. An observation that compares the tips with each other; it
    measures no volume and cannot see a fault common to every column.
    """
    hub = get_hub()
    wanted = request.get("cameras")
    cameras = [config.id for config in hub.configs() if config.enabled and (not wanted or config.id in wanted)]
    max_stale_ms = int(request.get("max_stale_ms") or 2000)
    reports = [await asyncio.to_thread(_tip_columns_for, camera_id, request, max_stale_ms) for camera_id in cameras]
    findings = checks.combine_findings([report["findings"] for report in reports if report["usable"]])
    if not findings:
        findings = [{
            "check": "tips_uniformity", "target": "head/tips", "camera": None, "cameras": [], "expected": "uniform",
            "expected_label": "tips", "observed": "unknown", "verdict": "unknown", "confidence": 0.0, "change": None,
            "region_px": [], "odd_columns": [], "columns_seen": 0,
            "reason": "no camera could check it" if reports else "no camera is set up",
        }]
    return {
        "checked_at": time.time(),
        "findings": findings,
        "cameras": [{key: value for key, value in report.items() if key != "findings"} for report in reports],
    }


def _compare_pair(pair: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"id": pair.get("id")}
    try:
        reference = checks.decode(base64.b64decode(pair["reference"]))
        current = checks.decode(base64.b64decode(pair["current"]))
    except (KeyError, TypeError, ValueError):
        reference = current = None
    if reference is None or current is None:
        return {**result, "verdict": "unknown", "reason": "a picture could not be read", "changed": None, "cells": []}
    return {**result, **checks.compare_pictures(reference, current)}


@router.post("/compare/pictures")
async def compare_pictures(request: dict[str, Any]) -> dict[str, Any]:
    """Compare pairs of pictures from the same camera.

    Body: ``{"pairs": [{"id", "reference": <base64 JPEG>, "current": <base64 JPEG>}]}``, at most 40 pairs.
    Used to compare each step of a run with the same step of a reference run. No camera is involved.
    """
    pairs = request.get("pairs")
    if not isinstance(pairs, list) or len(pairs) > 40:
        raise HTTPException(status_code=400, detail="Between 0 and 40 pairs of pictures are compared at a time")
    return {"results": [await asyncio.to_thread(_compare_pair, pair) for pair in pairs]}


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
