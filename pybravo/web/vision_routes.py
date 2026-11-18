"""Camera routes on the main server.

Everything here is a pass-through to the vision service, which owns the
cameras. Calls to it run on their own small thread pool. They must never use
the default pool: motion steps run there, and a slow camera must not be able
to delay one.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, WebSocket
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from pybravo.vision.frames import unpack_frame_message
from pybravo.vision.mjpeg import format_part
from pybravo.vision_client import VisionServiceClient, VisionServiceError
from pybravo.web.video_server import VIDEO_PATH
from pybravo.web.vision_relay import RelayRegistry

logger = logging.getLogger(__name__)

_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vision-call")
_STREAM_BOUNDARY = b"pybravoframe"
_PASSED_HEADERS = ("x-frame-seq", "x-captured-at", "x-received-at", "x-frame-offset-ms",
                   "x-depth-aligned-to-color", "x-depth-units", "x-depth-sequence", "x-depth-stream-id")

relays = RelayRegistry()


async def vision_call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a blocking vision-service call off the event loop, on the vision pool."""
    return await asyncio.get_running_loop().run_in_executor(_EXECUTOR, partial(function, *args, **kwargs))


def _http_error(exc: VisionServiceError) -> HTTPException:
    """The vision service's own status and message, or 503 when it is unreachable."""
    detail = str(exc)
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict) and "detail" in parsed:
            detail = str(parsed["detail"])
    except ValueError:
        pass
    return HTTPException(status_code=getattr(exc, "status_code", None) or 503, detail=detail)


class CameraControlRequest(BaseModel):
    var: str
    val: str


class CameraDiscoverRequest(BaseModel):
    timeout_s: float = 1.5


def build_camera_router(*, require_enabled: Callable[[], Any], client: Callable[[], VisionServiceClient],
                        video_port: Callable[[], int | None] = lambda: None,
                        scene: Callable[[], dict[str, Any]] | None = None,
                        deck_request: Callable[[], dict[str, Any]] | None = None,
                        observe: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                        card_origins: Callable[..., dict[str, Any]] | None = None) -> APIRouter:
    """Routes under ``/api/vision/cameras`` and ``/ws/vision``.

    ``require_enabled`` raises 404 when the active profile has vision off;
    ``client`` returns a client for the configured vision service;
    ``video_port`` returns the port of the separate video server, if one runs;
    ``scene`` returns what the software believes is on the deck;
    ``deck_request`` returns what a deck check asks the vision service;
    ``observe`` turns a deck check's result into an observation for a planner;
    ``card_origins`` says where a printed deck card lies on each taught position.
    """
    router = APIRouter()
    meta = {"tags": ["Vision"]}

    @router.get("/api/vision/video", summary="Where pages get live video", **meta)
    async def video_address() -> dict:
        """The port of the separate video server, or null when pages should use ``/ws/vision``.

        Video has a port of its own so that nothing this server is busy with
        can hold up a frame. The socket there is ``ws://<host>:<port>/vision/<camera id>``
        and carries the same messages as ``/ws/vision/<camera id>``. It refuses
        viewers while the active profile has vision off.
        """
        return {"port": video_port(), "path": VIDEO_PATH}

    async def _json(path: str, *, method: str = "GET", payload: dict | None = None, timeout: float = 5.0) -> dict:
        require_enabled()
        try:
            return await vision_call(client().request_json, path, method=method, payload=payload, timeout=timeout)
        except VisionServiceError as exc:
            raise _http_error(exc) from exc

    async def _image(path: str, timeout: float) -> Response:
        require_enabled()
        try:
            content, content_type, headers = await vision_call(client().request_raw, path, timeout=timeout)
        except VisionServiceError as exc:
            raise _http_error(exc) from exc
        passed = {name: value for name, value in headers.items() if name.lower() in _PASSED_HEADERS}
        passed["Cache-Control"] = "no-store"
        return Response(content=content, media_type=content_type, headers=passed)

    @router.get("/api/vision/cameras", summary="List cameras and their status", **meta)
    async def list_cameras() -> dict:
        """Every configured camera with whether it is delivering frames, its frame rate and any error."""
        return await _json("/cameras")

    @router.get("/api/vision/depth/point", summary="Measure a pixel in the depth camera's coordinates", **meta)
    async def depth_point(x: int, y: int) -> dict:
        """Factory-calibrated XYZ in millimetres; this is not a robot motion target."""
        return await _json("/depth/point?" + urlencode({"x": x, "y": y}))

    @router.post("/api/vision/cameras/discover", summary="Find network cameras", **meta)
    async def discover_cameras(request: CameraDiscoverRequest | None = None) -> dict:
        """Network cameras that answer the discovery broadcast now, marking any already configured."""
        timeout_s = (request or CameraDiscoverRequest()).timeout_s
        return await _json("/cameras/discover", method="POST", payload={"timeout_s": timeout_s},
                           timeout=timeout_s + 5.0)

    @router.post("/api/vision/cameras/reload", summary="Read the camera list from disk again", **meta)
    async def reload_cameras() -> dict:
        return await _json("/cameras/reload", method="POST", payload={})

    @router.post("/api/vision/cameras", summary="Add or replace a camera", **meta)
    async def add_camera(config: dict[str, Any]) -> dict:
        """Adds a camera to the list kept in the untracked camera file and starts it."""
        return await _json("/cameras", method="POST", payload=config, timeout=15.0)

    @router.delete("/api/vision/cameras/{camera_id}", summary="Remove a camera", **meta)
    async def remove_camera(camera_id: str) -> dict:
        return await _json(f"/cameras/{camera_id}", method="DELETE", timeout=15.0)

    @router.post("/api/vision/cameras/{camera_id}/control", summary="Change a camera setting", **meta)
    async def control_camera(camera_id: str, request: CameraControlRequest) -> dict:
        return await _json(f"/cameras/{camera_id}/control", method="POST", payload=request.model_dump(),
                           timeout=50.0 if request.var in ('capture', 'depth_mode') else 15.0)

    @router.get("/api/vision/cameras/{camera_id}/femto/status", summary="Get Femto capture and depth status", **meta)
    async def femto_status(camera_id: str) -> dict:
        return await _json(f"/cameras/{quote(camera_id, safe='')}/femto/status")

    @router.get("/api/vision/cameras/{camera_id}/femto/calibration", summary="Review Femto depth calibration", **meta)
    async def femto_calibration(camera_id: str, run_id: str | None = None) -> dict:
        query = "?" + urlencode({"run_id": run_id}) if run_id is not None else ""
        return await _json(f"/cameras/{quote(camera_id, safe='')}/femto/calibration{query}")

    @router.post("/api/vision/cameras/{camera_id}/femto/calibration", summary="Check Femto depth against the deck", **meta)
    async def femto_calibration_run(camera_id: str) -> dict:
        return await _json(f"/cameras/{quote(camera_id, safe='')}/femto/calibration", method="POST", payload={})

    @router.get("/api/vision/cameras/{camera_id}/depth/native/frame", summary="Get native Femto depth preview", **meta)
    async def camera_native_depth_frame(camera_id: str) -> Response:
        return await _image(f"/cameras/{quote(camera_id, safe='')}/depth/native/frame", timeout=3.0)

    @router.get('/api/vision/cameras/{camera_id}/depth/registered/frame', **meta)
    async def femto_registered_rgb(camera_id: str):
        return await _image(f"/cameras/{quote(camera_id, safe='')}/depth/registered/frame", timeout=5.0)

    @router.get('/api/vision/cameras/{camera_id}/femto/point', **meta)
    async def femto_depth_point(camera_id: str, x: int, y: int, sequence: int, stream_id: str | None = None):
        parameters = {'x': x, 'y': y, 'sequence': sequence}
        if stream_id is not None:
            parameters['stream_id'] = stream_id
        query = urlencode(parameters)
        return await _json(f"/cameras/{quote(camera_id, safe='')}/femto/point?{query}")

    @router.get('/api/vision/cameras/{camera_id}/femto/calibration/image', **meta)
    async def femto_review_image(camera_id: str, run_id: str):
        query = urlencode({'run_id': run_id})
        return await _image(f"/cameras/{quote(camera_id, safe='')}/femto/calibration/image?{query}", timeout=5.0)

    @router.get("/api/vision/scene", summary="What the software believes is on the deck", **meta)
    async def expected_scene() -> dict:
        """Pads and labware as boxes in machine millimetres (Z up), and named points for calibration.

        Built from the profile's teachpoints and the deck model. Nothing is
        read from the instrument or from a camera: this is what the software
        expects to be there, for drawing over a picture or comparing with one.
        """
        require_enabled()
        if scene is None:
            raise HTTPException(status_code=503, detail="No deck model is available")
        return scene()

    @router.get("/api/vision/cameras/{camera_id}/calibration", summary="Get a camera's solved position", **meta)
    async def camera_calibration(camera_id: str) -> dict:
        return await _json(f"/cameras/{camera_id}/calibration")

    @router.post("/api/vision/cameras/{camera_id}/calibration/solve",
                 summary="Fit a camera to known points without saving", **meta)
    async def solve_camera_calibration(camera_id: str, request: dict[str, Any]) -> dict:
        """Body: ``{"points": [{"label", "world": [x, y, z], "pixel": [u, v]}], "width", "height"}``."""
        return await _json(f"/cameras/{camera_id}/calibration/solve", method="POST", payload=request, timeout=30.0)

    @router.post("/api/vision/cameras/{camera_id}/calibration/cards",
                 summary="Place a camera from the printed deck cards, without saving", **meta)
    async def camera_calibration_from_cards(camera_id: str, request: dict[str, Any] | None = None) -> dict:
        """Reads the deck position cards in the camera's picture and fits the camera to them.

        Body, all optional: ``at`` (the capture time of the picture to read, from a frame's
        ``X-Captured-At``), ``card_thickness_mm``, ``raised_mm`` (a height per deck position for a
        card stood on something, such as ``{"5": 14.4}``), and ``larger_picture`` (default true: a
        camera that can take a larger still of the same view is asked for one, which reads markers too
        small for the live picture and pauses a network camera's stream for about a second). A card is
        taken to lie in the middle of its pad, as a plate does.

        Nothing is saved and nothing moves. ``calibration`` is the fit, or null with ``problem`` saying
        why; ``points`` can be sent to the save route as they are. A card that does not line up with the
        others is left out and named in ``messages``. ``steadiness`` says how far the fit could be out
        away from the cards, which the fit's own error does not show.
        """
        require_enabled()
        if card_origins is None:
            raise HTTPException(status_code=503, detail="No deck model is available")
        body = request or {}
        try:
            placed = card_origins(thickness_mm=body.get("card_thickness_mm"), raised_mm=body.get("raised_mm"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not placed["cards"]:
            raise HTTPException(status_code=409, detail="No deck location is taught, so a card cannot be placed")
        payload = {"cards": placed["cards"], "at": body.get("at"), "focal_hint_px": body.get("focal_hint_px"),
                   "larger_picture": body.get("larger_picture", True)}
        result = await _json(f"/cameras/{camera_id}/calibration/cards", method="POST", payload=payload, timeout=60.0)
        result["placed"] = {key: placed[key] for key in ("card_thickness_mm", "raised_mm")}
        return result

    @router.put("/api/vision/cameras/{camera_id}/calibration", summary="Fit a camera and keep the result", **meta)
    async def save_camera_calibration(camera_id: str, request: dict[str, Any]) -> dict:
        return await _json(f"/cameras/{camera_id}/calibration", method="PUT", payload=request, timeout=30.0)

    @router.delete("/api/vision/cameras/{camera_id}/calibration", summary="Forget a camera's position", **meta)
    async def delete_camera_calibration(camera_id: str) -> dict:
        return await _json(f"/cameras/{camera_id}/calibration", method="DELETE")

    def _for_tips(tip_id: str | None, **more: str) -> str:
        """The query that says which kind of tip is meant, with anything else to send."""
        query = {**({"tip_id": tip_id} if tip_id else {}), **more}
        return f"?{urlencode(query)}" if query else ""

    @router.get("/api/vision/cameras/{camera_id}/tip-view", summary="A camera's saved view of one kind of tip", **meta)
    async def camera_tip_view(camera_id: str, tip_id: str | None = None) -> dict:
        """``tip_view`` is null until tips of this kind have been found in this camera's picture.

        ``tip_id`` is a tip's id from the tip list (``/api/tips``); left out, it is the view kept for tips
        whose kind was not said. ``saved_for`` lists the kinds of tip this camera has a view for.
        """
        return await _json(f"/cameras/{camera_id}/tip-view{_for_tips(tip_id)}")

    @router.post("/api/vision/cameras/{camera_id}/tip-view",
                 summary="Find the tips in a camera's picture and straighten its view of them", **meta)
    async def find_camera_tip_view(camera_id: str, request: dict[str, Any]) -> dict:
        """Body: ``count`` (tips in the row facing the camera) and ``pitch_mm`` (distance between neighbours).

        Optional: ``tip_id`` (the kind of tip on the head, from the tip list; the view is kept for that
        kind), ``larger_picture`` (default true: a camera that can take a larger still is asked for one,
        which pauses a network camera's stream for about a second) and ``save`` (default true).
        Nothing about the tip's shape or size is needed.

        Finds the row of tips and works out the transform that makes them upright, evenly spaced and
        level, with their ends on one row. Nothing moves. The whole row must be in the picture; a plain
        dark or pale card behind the tips makes the result exact, and ``messages`` says when it is not.
        ``found`` is false with ``problem`` when no such row can be made out, and what was saved before
        is kept.
        """
        return await _json(f"/cameras/{camera_id}/tip-view", method="POST", payload=request, timeout=60.0)

    @router.delete("/api/vision/cameras/{camera_id}/tip-view", summary="Forget a camera's view of one kind of tip",
                   **meta)
    async def delete_camera_tip_view(camera_id: str, tip_id: str | None = None) -> dict:
        return await _json(f"/cameras/{camera_id}/tip-view{_for_tips(tip_id)}", method="DELETE")

    @router.get("/api/vision/cameras/{camera_id}/tip-view/frame",
                summary="A camera's newest picture with the tips straightened", **meta)
    async def camera_tip_view_frame(camera_id: str, lines: bool = False, tip_id: str | None = None) -> Response:
        """A JPEG in which every tip is upright and the tip ends are on one row; ``lines`` marks them."""
        query = _for_tips(tip_id, lines="true" if lines else "false")
        return await _image(f"/cameras/{camera_id}/tip-view/frame{query}", timeout=10.0)

    @router.get("/api/vision/cameras/{camera_id}/baseline", summary="Whether a camera has an empty-deck picture",
                **meta)
    async def camera_baseline(camera_id: str) -> dict:
        """``exists`` and ``stale``: a picture older than the camera's solved position no longer applies."""
        return await _json(f"/cameras/{camera_id}/baseline")

    @router.post("/api/vision/cameras/{camera_id}/baseline", summary="Keep the current picture as the empty deck",
                 **meta)
    async def capture_camera_baseline(camera_id: str) -> dict:
        """The deck must be empty and the head out of the camera's view when this is called."""
        return await _json(f"/cameras/{camera_id}/baseline", method="POST", payload={}, timeout=15.0)

    @router.delete("/api/vision/cameras/{camera_id}/baseline", summary="Remove a camera's empty-deck picture", **meta)
    async def delete_camera_baseline(camera_id: str) -> dict:
        return await _json(f"/cameras/{camera_id}/baseline", method="DELETE")

    @router.get("/api/vision/cameras/{camera_id}/baseline/image", summary="A camera's empty-deck picture", **meta)
    async def camera_baseline_image(camera_id: str) -> Response:
        return await _image(f"/cameras/{camera_id}/baseline/image", timeout=5.0)

    @router.post("/api/vision/checks/deck", summary="Compare the deck in view with the deck model now", **meta)
    async def check_deck_now() -> dict:
        """Asks the cameras whether each position looks occupied, and compares that with the deck model.

        Each finding has ``verdict`` ``ok``, ``mismatch`` or ``unknown``, and ``cameras`` says why any
        camera could not take part. Nothing is held or changed by this: it is the same check a run
        makes before its first step, on demand. It sees whether a position is occupied, not what is in it.
        """
        require_enabled()
        if deck_request is None:
            raise HTTPException(status_code=503, detail="No deck model is available")
        return await _json("/checks/deck", method="POST", payload=deck_request(), timeout=20.0)

    @router.get("/api/vision/observation", summary="What the cameras see on the deck, beside the deck model", **meta)
    async def deck_observation_now() -> dict:
        """Per deck position: what the deck model holds, whether the cameras see it occupied, and whether
        the two agree. Made for a planner preparing a run, to save asking a person what a camera can
        already see. It reads cameras and changes nothing. A position no camera could see is ``unknown``,
        not empty, and the cameras never say what labware is in a position."""
        require_enabled()
        if deck_request is None or observe is None:
            raise HTTPException(status_code=503, detail="No deck model is available")
        result = await _json("/checks/deck", method="POST", payload=deck_request(), timeout=20.0)
        return observe(result)

    @router.get("/api/vision/cameras/{camera_id}/frame", summary="Get a buffered camera frame", **meta)
    async def camera_frame(camera_id: str, at: float | None = None, wait_ms: int = 0,
                           max_stale_ms: int | None = None) -> Response:
        """The newest frame, or with ``at`` the one nearest that moment (host clock, seconds)."""
        query = {key: value for key, value in (("at", at), ("wait_ms", wait_ms or None),
                                                ("max_stale_ms", max_stale_ms)) if value is not None}
        path = f"/cameras/{camera_id}/frame" + ("?" + urlencode(query) if query else "")
        return await _image(path, timeout=5.0 + wait_ms / 1000.0)

    @router.get("/api/vision/cameras/{camera_id}/still", summary="Take one picture now", **meta)
    async def camera_still(camera_id: str, framesize: str | None = None) -> Response:
        """One picture taken now, at a larger size if the camera supports it. Pauses that camera's stream."""
        path = f"/cameras/{camera_id}/still" + ("?" + urlencode({"framesize": framesize}) if framesize else "")
        return await _image(path, timeout=20.0)

    @router.get("/api/vision/cameras/{camera_id}/stream", include_in_schema=False)
    async def camera_stream(camera_id: str) -> StreamingResponse:
        require_enabled()
        relay = relays.relay(client().base_url, camera_id)

        async def parts():
            queue = relay.subscribe()
            try:
                while True:
                    captured_at, seq, jpeg = unpack_frame_message(await queue.get())
                    yield format_part(jpeg, _STREAM_BOUNDARY,
                                      {"X-Seq": str(seq), "X-Timestamp": f"{captured_at:.6f}"})
            finally:
                relay.unsubscribe(queue)

        return StreamingResponse(parts(), media_type="multipart/x-mixed-replace;boundary=" + _STREAM_BOUNDARY.decode())

    @router.websocket("/ws/vision/{camera_id}")
    async def camera_socket(websocket: WebSocket, camera_id: str) -> None:
        """Frames as binary messages: 8-byte capture time, 4-byte frame number, then the JPEG."""
        try:
            require_enabled()
        except HTTPException as exc:
            await websocket.close(code=4404, reason=str(exc.detail))
            return
        await websocket.accept()
        relay = relays.relay(client().base_url, camera_id)
        queue = relay.subscribe()

        async def send_frames() -> None:
            while True:
                await websocket.send_bytes(await queue.get())

        async def wait_for_close() -> None:
            # A viewer that leaves while the camera is idle would otherwise
            # go unnoticed until the next frame.
            while (await websocket.receive()).get("type") != "websocket.disconnect":
                pass

        tasks = [asyncio.ensure_future(send_frames()), asyncio.ensure_future(wait_for_close())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            relay.unsubscribe(queue)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return router
