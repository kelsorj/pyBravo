"""Starting the vision service and relaying its streams from the main server."""

import sys
import threading

import pytest
from fastapi import HTTPException

from pybravo.vision_client import VisionServiceError
from pybravo.web import server


class _Vision:
    enabled = True
    service_url = "http://127.0.0.1:9"
    sdk_root = "external/pyorbbecsdk"


class _Bravo:
    class profile:
        vision = _Vision()


@pytest.fixture
def vision_on(monkeypatch):
    monkeypatch.setattr(server, "get_bravo", lambda: _Bravo())


class _Client:
    """Stands in for the vision service; records which thread each call ran on."""

    base_url = "http://127.0.0.1:9"

    def __init__(self, status=None):
        self.status = status
        self.threads = []

    def url_for(self, path):
        return self.base_url + path

    def request_json(self, path, **kwargs):
        self.threads.append(threading.current_thread().name)
        if self.status is None:
            raise VisionServiceError("Vision service unavailable at http://127.0.0.1:9")
        return self.status


async def test_start_reports_a_service_that_is_already_running(vision_on, monkeypatch):
    client = _Client(status={"ok": True})
    monkeypatch.setattr(server, "_vision_client", lambda: client)
    monkeypatch.setattr(server.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start a second service"))

    assert await server.start_vision_service() == {"status": "already_running", "service": {"ok": True}}
    # The status check ran on the vision pool, not on the event loop or the default pool.
    assert client.threads and all(name.startswith("vision-call") for name in client.threads)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows starts the service through its batch launcher")
async def test_start_launches_the_service_detached_with_the_profile_settings(vision_on, monkeypatch):
    monkeypatch.setattr(server, "_vision_client", lambda: _Client(status=None))
    launched = {}

    def popen(command, **kwargs):
        launched.update(command=command, **kwargs)

    monkeypatch.setattr(server.subprocess, "Popen", popen)
    result = await server.start_vision_service()

    assert result["status"] == "starting" and result["service_url"] == "http://127.0.0.1:9"
    assert launched["command"] == [sys.executable, "-B", "-m", "pybravo.vision_service"]
    assert launched["start_new_session"] is True
    assert launched["env"]["PYBRAVO_VISION_SERVICE_URL"] == "http://127.0.0.1:9"
    assert launched["stdout"] is server.subprocess.DEVNULL


async def test_start_is_refused_when_vision_is_disabled(monkeypatch):
    class Off:
        class profile:
            class vision:
                enabled = False

    monkeypatch.setattr(server, "get_bravo", lambda: Off())
    with pytest.raises(HTTPException) as refused:
        await server.start_vision_service()
    assert refused.value.status_code == 404


@pytest.mark.parametrize("endpoint,path", [
    (server.get_vision_stream_depth, "/stream/depth"),
    (server.get_vision_stream_depth_native, "/stream/depth/native"),
])
async def test_service_stream_is_relayed_and_an_unreachable_service_is_a_503(vision_on, monkeypatch, endpoint, path):
    monkeypatch.setattr(server, "_vision_client", lambda: _Client())

    async def fake_stream(url):
        async def body():
            yield b"--frame\r\n"

        assert url == "http://127.0.0.1:9" + path
        return "multipart/x-mixed-replace; boundary=frame", body()

    monkeypatch.setattr(server, "open_http_stream", fake_stream)
    response = await endpoint()
    assert response.media_type == "multipart/x-mixed-replace; boundary=frame"
    assert [chunk async for chunk in response.body_iterator] == [b"--frame\r\n"]

    async def refused(url):
        raise ConnectionRefusedError("nothing listening")

    monkeypatch.setattr(server, "open_http_stream", refused)
    with pytest.raises(HTTPException) as down:
        await server.get_vision_stream()
    assert down.value.status_code == 503 and "unavailable" in down.value.detail


async def test_native_preview_uses_the_full_depth_route_off_the_server_thread(vision_on, monkeypatch):
    def request_bytes(path, **kwargs):
        assert path == "/preview/depth/native"
        assert threading.current_thread().name.startswith("vision-call")
        return b"native-depth-image", "image/jpeg"

    client = _Client()
    client.request_bytes = request_bytes
    monkeypatch.setattr(server, "_vision_client", lambda: client)
    response = await server.get_vision_preview_depth_native()
    assert response.body == b"native-depth-image"
    assert response.headers["Cache-Control"] == "no-store"


async def test_existing_vision_proxies_still_answer_and_map_errors(vision_on, monkeypatch):
    monkeypatch.setattr(server, "_vision_client", lambda: _Client(status={"camera": "ok"}))
    assert await server.get_vision_status() == {"camera": "ok"}

    monkeypatch.setattr(server, "_vision_client", lambda: _Client(status=None))
    with pytest.raises(HTTPException) as down:
        await server.get_vision_status()
    assert down.value.status_code == 503


def test_camera_routes_are_in_the_api_schema_under_vision():
    paths = server.app.openapi()["paths"]
    assert paths["/api/vision/cameras"]["get"]["tags"] == ["Vision"]
    assert paths["/api/vision/cameras"]["get"]["summary"] == "List cameras and their status"
    assert "/api/vision/cameras/{camera_id}/frame" in paths
    assert "/api/vision/cameras/{camera_id}/stream" not in paths      # endless responses are left out


def test_video_port_follows_the_server_port_unless_told_otherwise(monkeypatch):
    monkeypatch.delenv("PYBRAVO_VIDEO_PORT", raising=False)
    assert server._video_port(8000) == 8001
    assert server._video_port(65535) is None
    monkeypatch.setenv("PYBRAVO_VIDEO_PORT", "9100")
    assert server._video_port(8000) == 9100
    for off in ("0", "off", "OFF", "none"):
        monkeypatch.setenv("PYBRAVO_VIDEO_PORT", off)
        assert server._video_port(8000) is None
    for wrong in ("video", "70000", "-4"):
        monkeypatch.setenv("PYBRAVO_VIDEO_PORT", wrong)
        assert server._video_port(8000) == 8001


def test_video_address_route_is_in_the_api_schema():
    assert "/api/vision/video" in server.app.openapi()["paths"]


def test_vision_service_gives_up_waiting_for_viewers_when_asked_to_stop(monkeypatch):
    """A video stream never ends by itself, so a stop with no time limit never finishes."""
    import uvicorn

    from pybravo import vision_service

    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: started.update(options))
    monkeypatch.setattr(vision_service, "_request_camera_access", lambda: None)
    monkeypatch.setenv("PYBRAVO_VISION_SERVICE_URL", "http://127.0.0.1:8123")
    vision_service.main()
    assert started["host"] == "127.0.0.1" and started["port"] == 8123
    assert 0 < started["timeout_graceful_shutdown"] <= 5
