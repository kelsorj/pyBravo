"""Video relayed from the vision service through the main server."""

import asyncio
import io
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException

from pybravo.vision import hub_api
from pybravo.vision.config import CameraConfig
from pybravo.vision.frames import unpack_frame_message
from pybravo.vision.hub import CameraHub
from pybravo.vision.mjpeg import MjpegReader, boundary_from_content_type
from pybravo.vision.sources.base import CameraSource
from pybravo.vision_client import VisionServiceClient, VisionServiceError
from pybravo.web import vision_routes
from pybravo.web.vision_relay import (
    CameraRelay,
    RelayRegistry,
    camera_socket_url,
    open_http_stream,
    subscription,
)
from tests.fakes.fake_camera_device import frame_jpeg, frame_seq


class TickingSource(CameraSource):
    """Publishes a numbered frame every few milliseconds."""

    kind = "ticking"

    def __init__(self, config):
        super().__init__(config.id, name=config.name, roles=config.roles)

    def _pump(self):
        while not self._stop.is_set():
            self._publish(frame_jpeg(self._seq + 1))
            self._stop.wait(0.01)


@pytest.fixture
def vision_service():
    """A real vision service on a loopback port, with one ticking camera."""
    hub = CameraHub([CameraConfig("side", "synthetic")], factory=TickingSource)
    hub.start()
    hub_api.set_hub(hub)
    app = FastAPI()
    app.include_router(hub_api.router)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)
    hub.stop()
    hub_api.set_hub(None)


def _endpoints(service_url, enabled=True):
    def require_enabled():
        if not enabled:
            raise HTTPException(status_code=404, detail="Vision feature is disabled in the active profile")

    router = vision_routes.build_camera_router(require_enabled=require_enabled,
                                               client=lambda: VisionServiceClient(service_url))
    return {(route.path, tuple(sorted(getattr(route, "methods", None) or ["WS"]))): route.endpoint
            for route in router.routes}


def test_camera_socket_url_follows_the_service_address():
    assert camera_socket_url("http://127.0.0.1:8101", "side") == "ws://127.0.0.1:8101/cameras/side/ws"
    assert camera_socket_url("https://vision.example:9000/", "top") == "wss://vision.example:9000/cameras/top/ws"


async def test_relay_shares_one_upstream_connection_and_stops_when_nobody_listens(vision_service):
    registry = RelayRegistry()
    relay = registry.relay(vision_service, "side")
    assert registry.relay(vision_service, "side") is relay

    first, second = relay.subscribe(), relay.subscribe()
    one = await asyncio.wait_for(first.get(), 3)
    two = await asyncio.wait_for(second.get(), 3)
    assert frame_seq(unpack_frame_message(one)[2]) is not None and unpack_frame_message(two)[1] >= 1
    assert relay.connected and relay.subscribers == 2

    relay.unsubscribe(first)
    assert relay.subscribers == 1 and relay._task is not None
    relay.unsubscribe(second)
    assert relay.subscribers == 0 and relay._task is None and relay.connected is False
    await registry.close()


async def test_slow_reader_gets_the_newest_frame_not_a_backlog(vision_service):
    relay = CameraRelay(camera_socket_url(vision_service, "side"))
    queue = relay.subscribe()
    first = unpack_frame_message(await asyncio.wait_for(queue.get(), 3))[1]
    await asyncio.sleep(0.2)                       # many frames arrive while this reader is idle
    assert queue.qsize() == 1                      # only one is waiting
    newest = unpack_frame_message(await queue.get())[1]
    assert newest >= first + 5
    await relay.close()


async def test_relay_keeps_trying_while_the_service_is_down_and_recovers(monkeypatch):
    monkeypatch.setattr("pybravo.web.vision_relay._FIRST_RETRY_S", 0.02)
    relay = CameraRelay("ws://127.0.0.1:9/cameras/side/ws")
    queue = relay.subscribe()
    await asyncio.sleep(0.1)
    assert relay.connected is False and queue.empty() and not relay._task.done()
    await relay.close()


async def test_subscription_unsubscribes_when_the_reader_stops(vision_service):
    relay = CameraRelay(camera_socket_url(vision_service, "side"))
    frames = subscription(relay)
    assert isinstance(await asyncio.wait_for(frames.__anext__(), 3), bytes)
    assert relay.subscribers == 1
    await frames.aclose()
    assert relay.subscribers == 0


async def test_http_stream_passes_the_service_stream_through_unframed(vision_service):
    content_type, body = await open_http_stream(vision_service + "/cameras/side/stream")
    assert content_type.startswith("multipart/x-mixed-replace")
    data = b""
    async for chunk in body:
        data += chunk
        if data.count(b"Content-Length") >= 3:
            break
    await body.aclose()
    parts = list(MjpegReader(io.BytesIO(data), boundary_from_content_type(content_type)))
    assert len(parts) >= 2 and all(frame_seq(part.jpeg) for part in parts)

    with pytest.raises(ConnectionError):
        await open_http_stream(vision_service + "/cameras/missing/stream")
    with pytest.raises(OSError):
        await open_http_stream("http://127.0.0.1:9/stream", timeout_s=0.5)


async def test_vision_calls_run_on_their_own_thread_pool():
    name = await vision_routes.vision_call(lambda: threading.current_thread().name)
    assert name.startswith("vision-call")
    assert await vision_routes.vision_call(lambda a, b=0: a + b, 2, b=3) == 5


async def test_camera_routes_pass_through_to_the_service(vision_service):
    routes = _endpoints(vision_service)
    listing = await routes[("/api/vision/cameras", ("GET",))]()
    assert [camera["id"] for camera in listing["cameras"]] == ["side"]

    frame = await routes[("/api/vision/cameras/{camera_id}/frame", ("GET",))]("side")
    assert frame.media_type == "image/jpeg" and frame_seq(frame.body) >= 1
    assert frame.headers["x-frame-seq"] and frame.headers["x-captured-at"]
    assert frame.headers["cache-control"] == "no-store"

    past = await routes[("/api/vision/cameras/{camera_id}/frame", ("GET",))]("side", at=time.time() - 0.05)
    assert "x-frame-offset-ms" in past.headers


async def test_camera_routes_report_the_service_status_code_and_a_dead_service():
    with pytest.raises(HTTPException) as down:
        await _endpoints("http://127.0.0.1:9")[("/api/vision/cameras", ("GET",))]()
    assert down.value.status_code == 503 and "unavailable" in down.value.detail

    with pytest.raises(HTTPException) as disabled:
        await _endpoints("http://127.0.0.1:9", enabled=False)[("/api/vision/cameras", ("GET",))]()
    assert disabled.value.status_code == 404


async def test_unknown_camera_is_a_404_from_the_service_not_a_503(vision_service):
    routes = _endpoints(vision_service)
    with pytest.raises(HTTPException) as missing:
        await routes[("/api/vision/cameras/{camera_id}/frame", ("GET",))]("nope")
    assert missing.value.status_code == 404 and "nope" in missing.value.detail


async def test_stream_route_serves_frames_from_the_relay(vision_service):
    routes = _endpoints(vision_service)
    response = await routes[("/api/vision/cameras/{camera_id}/stream", ("GET",))]("side")
    iterator = response.body_iterator
    data = await asyncio.wait_for(iterator.__anext__(), 3) + await asyncio.wait_for(iterator.__anext__(), 3)
    await iterator.aclose()
    parts = list(MjpegReader(io.BytesIO(data), boundary_from_content_type(response.media_type)))
    assert len(parts) == 2 and parts[1].seq > parts[0].seq and parts[0].timestamp > 0
    await vision_routes.relays.close()


async def test_websocket_route_forwards_frame_messages_and_refuses_when_vision_is_off(vision_service):
    class FakeWebSocket:
        def __init__(self):
            self.accepted, self.closed, self.sent = False, None, []

        async def accept(self):
            self.accepted = True

        async def close(self, code=1000, reason=""):
            self.closed = code

        async def send_bytes(self, data):
            self.sent.append(data)
            if len(self.sent) == 3:
                raise RuntimeError("browser went away")

        async def receive(self):
            await asyncio.Event().wait()

    socket = FakeWebSocket()
    await asyncio.wait_for(_endpoints(vision_service)[("/ws/vision/{camera_id}", ("WS",))](socket, "side"), 5)
    assert socket.accepted and len(socket.sent) == 3
    assert [unpack_frame_message(m)[1] for m in socket.sent] == sorted(unpack_frame_message(m)[1] for m in socket.sent)
    assert vision_routes.relays.relay(vision_service, "side").subscribers == 0

    refused = FakeWebSocket()
    await _endpoints(vision_service, enabled=False)[("/ws/vision/{camera_id}", ("WS",))](refused, "side")
    assert refused.closed == 4404 and not refused.accepted
    await vision_routes.relays.close()


async def test_websocket_route_notices_a_viewer_leaving_while_the_camera_is_idle():
    class QuietWebSocket:
        accepted = False

        async def accept(self):
            self.accepted = True

        async def send_bytes(self, data):
            raise AssertionError("no frames were expected")

        async def receive(self):
            await asyncio.sleep(0.05)
            return {"type": "websocket.disconnect"}

    # Nothing is listening at this address, so no frame ever arrives.
    service = "http://127.0.0.1:9"
    socket = QuietWebSocket()
    await asyncio.wait_for(_endpoints(service)[("/ws/vision/{camera_id}", ("WS",))](socket, "side"), 3)
    assert socket.accepted and vision_routes.relays.relay(service, "side").subscribers == 0
    await vision_routes.relays.close()


def test_client_error_carries_the_service_status_code(vision_service):
    with pytest.raises(VisionServiceError) as error:
        VisionServiceClient(vision_service).request_raw("/cameras/nope/frame")
    assert error.value.status_code == 404
