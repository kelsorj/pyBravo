"""The UI's depth probe uses the vision service, including its refusal reasons."""

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from pybravo.vision_client import VisionServiceError
from pybravo.web.vision_routes import build_camera_router


def test_depth_probe_forwards_pixel_and_preserves_no_depth_error():
    class Service:
        def request_json(self, path, **kwargs):
            assert path == "/depth/point?x=12&y=34"
            raise VisionServiceError('{"detail":"No valid depth at this pixel"}', 422)

    app = FastAPI()
    app.include_router(build_camera_router(require_enabled=lambda: None, client=Service))
    response = TestClient(app).get("/api/vision/depth/point?x=12&y=34")
    assert response.status_code == 422
    assert response.json() == {"detail": "No valid depth at this pixel"}


def test_depth_probe_obeys_vision_disabled_and_rejects_noninteger_pixels():
    def disabled():
        raise HTTPException(404, "Vision is disabled")

    def must_not_connect():
        raise AssertionError("Disabled vision must not access the service")

    app = FastAPI()
    app.include_router(build_camera_router(require_enabled=disabled, client=must_not_connect))
    client = TestClient(app)
    assert client.get("/api/vision/depth/point?x=12&y=34").status_code == 404
    assert client.get("/api/vision/depth/point?x=nan&y=34").status_code == 422
