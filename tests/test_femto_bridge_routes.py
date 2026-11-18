"""Metric frame identity survives the vision service and main web proxy."""
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from pybravo.vision import hub_api
from pybravo.vision_client import VisionServiceError
from pybravo.web.vision_routes import build_camera_router

STREAM = 'abababababababababababababababab'


def test_hub_native_image_carries_exact_sequence_and_stream_headers(monkeypatch):
    source = SimpleNamespace(kind='femto_bridge',
                             native_depth_packet=Mock(return_value=(b'depth-jpeg', 1000.25, 7, STREAM)),
                             registered_rgb_jpeg=Mock(return_value=b'registered-jpeg'),
                             bridge_point=Mock(return_value={'z_mm': 450, 'sequence': 7}))
    monkeypatch.setattr(hub_api, '_source', lambda camera_id: source)
    app = FastAPI()
    app.include_router(hub_api.router)
    with TestClient(app) as client:
        image = client.get('/cameras/back/depth/native/frame')
        assert image.content == b'depth-jpeg'
        assert image.headers['x-depth-sequence'] == '7'
        assert image.headers['x-depth-stream-id'] == STREAM
        assert image.headers['x-captured-at'] == '1000.250000'
        assert image.headers['x-depth-aligned-to-color'] == 'false'
        assert client.get('/cameras/back/depth/registered/frame').content == b'registered-jpeg'
        point = client.get('/cameras/back/femto/point', params={'x': 1, 'y': 2, 'sequence': 7, 'stream_id': STREAM})
        assert point.json()['z_mm'] == 450
        source.bridge_point.assert_called_once_with(1, 2, 7, STREAM)
        source.kind = 'uvc'
        assert client.get('/cameras/back/depth/native/frame').status_code == 400


def test_main_proxy_preserves_depth_image_identity_and_point_query():
    service = SimpleNamespace(request_raw=Mock(return_value=(b'jpeg', 'image/jpeg', {
        'X-Depth-Sequence': '7', 'X-Depth-Stream-Id': STREAM, 'X-Depth-Units': 'mm',
        'X-Captured-At': '1000.25', 'X-Depth-Aligned-To-Color': 'false', 'Ignore-Me': 'private'})),
        request_json=Mock(return_value={'z_mm': 450}))
    app = FastAPI()
    app.include_router(build_camera_router(require_enabled=lambda: None, client=lambda: service))
    with TestClient(app) as client:
        image = client.get('/api/vision/cameras/back/depth/native/frame')
        assert image.headers['x-depth-sequence'] == '7'
        assert image.headers['x-depth-stream-id'] == STREAM
        assert image.headers['cache-control'] == 'no-store'
        assert 'ignore-me' not in image.headers
        point = client.get('/api/vision/cameras/back/femto/point',
                           params={'x': 1, 'y': 2, 'sequence': 7, 'stream_id': STREAM})
        assert point.json() == {'z_mm': 450}
        assert service.request_json.call_args.args == (
            '/cameras/back/femto/point?x=1&y=2&sequence=7&stream_id=' + STREAM,)


def test_main_proxy_preserves_stale_generation_refusal():
    service = SimpleNamespace(request_json=Mock(side_effect=VisionServiceError(
        '{"detail":"Camera stream changed"}', 409)))
    app = FastAPI()
    app.include_router(build_camera_router(require_enabled=lambda: None, client=lambda: service))
    with TestClient(app) as client:
        result = client.get('/api/vision/cameras/back/femto/point?x=1&y=2&sequence=7&stream_id=' + STREAM)
        assert result.status_code == 409
        assert result.json() == {'detail': 'Camera stream changed'}
