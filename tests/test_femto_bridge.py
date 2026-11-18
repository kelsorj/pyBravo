"""Main application bridge boundaries keep native depth and RGB distinct."""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from pybravo.vision.sources import femto_bridge as bridge
from pybravo.vision.sources.base import CameraError


def payload(**overrides):
    metadata = {'schema_version': 1, 'live': True, 'connected': True, 'generation': 1,
                'stream_id': 'abababababababababababababababab',
                'serial': 'TEST', 'depth_mode': 'wfov-binned', 'depth_units': 'mm',
                'depth_aligned_to_color': False, 'depth_captured_at': 1000.,
                'color_captured_at': 1000.01, 'depth_sequence': 4, 'color_sequence': 9,
                **overrides}
    ok, jpeg = cv2.imencode('.jpg', np.full((20, 30, 3), 123, np.uint8))
    assert ok
    output = io.BytesIO()
    np.savez(output, depth_mm=np.full((512, 512), 450, np.uint16), rgb_jpeg=jpeg.ravel(),
             metadata_json=np.frombuffer(json.dumps(metadata).encode(), np.uint8))
    return output.getvalue()


@pytest.mark.parametrize('url', ['http://127.0.0.1:8127', 'http://[::1]:8127/'])
def test_explicit_loopback_origin_is_supported(url):
    assert bridge.validate_bridge_url(url) == url.rstrip('/')


@pytest.mark.parametrize('url', ['https://127.0.0.1:8127', 'http://localhost:8127', 'http://10.0.0.1:8127',
                                'http://user:pass@127.0.0.1', 'http://127.0.0.1/other',
                                'http://127.0.0.1?host=example.com', 'http://127.0.0.1:0'])
def test_remote_or_ambiguous_control_origins_are_rejected(url):
    with pytest.raises(ValueError):
        bridge.validate_bridge_url(url)


def test_native_depth_does_not_populate_color_aligned_measurements():
    result = bridge.decode_snapshot(payload(), 'TEST', now=1000.1)
    assert result.frame.depth is None
    assert result.frame.depth_raw is None
    assert result.frame.depth_aligned_to_color is False
    assert result.frame.native_depth_raw.shape == (512, 512)
    assert result.frame.native_depth_raw.dtype == np.uint16
    assert np.all(result.frame.native_depth_raw == 450)
    assert result.frame.depth_scale_m == .001
    assert result.frame.timestamp == 1000
    assert result.frame.color.shape == (20, 30, 3)


@pytest.mark.parametrize('metadata', [
    {'serial': 'OTHER'}, {'schema_version': True}, {'live': False}, {'connected': False},
    {'generation': True}, {'depth_mode': 'nfov'}, {'depth_units': 'm'},
    {'depth_aligned_to_color': True}, {'depth_captured_at': 995}, {'color_captured_at': 1002},
    {'depth_captured_at': float('nan')}, {'color_sequence': 0}, {'depth_sequence': True},
])
def test_mismatched_identity_units_timing_or_generation_are_rejected(metadata):
    with pytest.raises(CameraError, match='Invalid Femto snapshot'):
        bridge.decode_snapshot(payload(**metadata), 'TEST', now=1000.1)


def test_snapshot_requires_bounded_pickle_free_archive_members():
    output = io.BytesIO()
    np.savez(output, depth_mm=np.array([object()], object), rgb_jpeg=np.array([1], np.uint8),
             metadata_json=np.frombuffer(b'{}', np.uint8))
    with pytest.raises(CameraError, match='plain numeric'):
        bridge.decode_snapshot(output.getvalue(), 'TEST')
    with pytest.raises(CameraError, match='Invalid Femto snapshot'):
        bridge.decode_snapshot(b'not a ZIP archive', 'TEST')


@pytest.mark.parametrize('path', ['http://example.com/status', '//example.com/status', '/arbitrary',
                                 '/control?run_id=x', '/calibration?run_id=../../x',
                                 '/calibration?run_id=one&run_id=two'])
def test_bridge_client_cannot_forward_arbitrary_operations(path):
    client = bridge.FemtoBridgeClient('http://127.0.0.1:8127')
    client.opener = Mock()
    with pytest.raises(CameraError, match='Unsupported'):
        client.request(path)
    client.opener.open.assert_not_called()


def test_controls_verify_camera_identity_before_sending_capture_command():
    client = Mock()
    client.json.side_effect = [{'serial': 'OTHER'}]
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=client)
    with pytest.raises(CameraError, match='serial'):
        source.control('capture', 'stop')
    client.json.assert_called_once_with('/status')


def test_successful_mode_change_invalidates_previous_cached_pair(monkeypatch):
    monkeypatch.setattr(bridge.time, 'time', lambda: 1000.1)
    client = Mock()
    client.json.side_effect = [{'serial': 'TEST'}, {'running': True, 'depth_mode': 'nfov'}]
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=client)
    source._snapshot = bridge.decode_snapshot(payload(), 'TEST', now=1000.1)
    assert source.latest_camera_frame() is not None
    result = source.control('depth_mode', 'nfov')
    assert result['depth_mode'] == 'nfov'
    assert source.latest_camera_frame() is None
    assert client.json.call_args.args == ('/control',)
    assert client.json.call_args.kwargs == {'payload': {'action': 'set_mode', 'depth_mode': 'nfov'}}


def test_calibration_review_preserves_run_id_and_disallows_path_traversal():
    client = Mock()
    client.json.side_effect = [{'serial': 'TEST'}, {'status': 'complete'}, {'serial': 'TEST'}]
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=client)
    assert source.bridge_calibration(run_id='20261118T010000Z')['status'] == 'complete'
    assert client.json.call_args.args == ('/calibration?run_id=20261118T010000Z',)
    with pytest.raises(CameraError, match='Invalid calibration run'):
        source.bridge_calibration(run_id='../x')


def test_stale_cached_pair_is_unavailable_even_when_http_polling_stops(monkeypatch):
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=Mock())
    source._snapshot = bridge.decode_snapshot(payload(), 'TEST', now=1000.1)
    monkeypatch.setattr(bridge.time, 'time', lambda: 1004.)
    assert source.latest_camera_frame() is None
    with pytest.raises(CameraError, match='fresh'):
        source.capture()


def test_native_packet_sequence_and_timestamp_are_from_the_same_encoded_frame(monkeypatch):
    monkeypatch.setattr(bridge.time, 'time', lambda: 1000.1)
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=Mock())
    original = bridge.decode_snapshot(payload(), 'TEST', now=1000.1)
    replacement = bridge.decode_snapshot(payload(depth_sequence=99, depth_captured_at=1000.05), 'TEST', now=1000.1)
    source._snapshot = original
    encode = cv2.imencode
    def concurrent_update(*args, **kwargs):
        source._snapshot = replacement
        return encode(*args, **kwargs)
    monkeypatch.setattr(cv2, 'imencode', concurrent_update)

    jpeg, captured_at, sequence, stream_id = source.native_depth_packet()

    assert sequence == 4
    assert stream_id == 'abababababababababababababababab'
    assert captured_at == 1000
    assert cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1).shape == (512, 512, 3)
    assert source._snapshot.metadata['depth_sequence'] == 99
    assert len(source.native_depth_jpeg()) == 2


def test_native_depth_palette_is_stable_when_distant_background_changes(monkeypatch):
    monkeypatch.setattr(bridge.time, 'time', lambda: 1000.1)
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=Mock())
    source._snapshot = bridge.decode_snapshot(payload(), 'TEST', now=1000.1)
    before = cv2.imdecode(np.frombuffer(source.native_depth_packet()[0], np.uint8), 1)
    source._snapshot.frame.native_depth_raw[:32, :32] = 6000
    after = cv2.imdecode(np.frombuffer(source.native_depth_packet()[0], np.uint8), 1)
    np.testing.assert_array_equal(before[256, 256], after[256, 256])
    assert not np.array_equal(before[8, 8], after[8, 8])
    source._snapshot.frame.native_depth_raw[:32, :32] = 0
    missing = cv2.imdecode(np.frombuffer(source.native_depth_packet()[0], np.uint8), 1)
    assert missing[8, 8].tolist() == [0, 0, 0]


def test_point_and_registered_preview_pass_through_real_client_operation_validation():
    requests = []
    def open_response(request, timeout):
        requests.append(request.full_url)
        if request.full_url.endswith('/status'):
            return io.BytesIO(b'{"serial":"TEST"}')
        if '/point?' in request.full_url:
            return io.BytesIO(b'{"z_mm":400,"sequence":12}')
        return io.BytesIO(b'jpeg-bytes')
    client = bridge.FemtoBridgeClient('http://127.0.0.1:8127')
    client.opener = SimpleNamespace(open=open_response)
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=client)

    assert source.bridge_point(7, 8, 12) == {'z_mm': 400, 'sequence': 12}
    assert source.registered_rgb_jpeg() == b'jpeg-bytes'
    assert requests == ['http://127.0.0.1:8127/status', 'http://127.0.0.1:8127/point?x=7&y=8&sequence=12',
                        'http://127.0.0.1:8127/status', 'http://127.0.0.1:8127/registered.jpg']


@pytest.mark.parametrize('path', ['/point?x=1&y=2', '/point?x=bad&y=2&sequence=1',
                                 '/point?x=1&y=2&sequence=1&x=3', '/registered.jpg?run_id=x'])
def test_point_and_registered_preview_reject_malformed_operations(path):
    client = bridge.FemtoBridgeClient('http://127.0.0.1:8127')
    client.opener = Mock()
    with pytest.raises(CameraError, match='Unsupported'):
        client.request(path)
    client.opener.open.assert_not_called()


def test_point_forwards_immutable_capture_identity():
    client = Mock()
    client.json.side_effect = [{'serial': 'TEST'}, {'z_mm': 400}]
    source = bridge.FemtoBridgeSource('back', serial='TEST', client=client)
    source.bridge_point(1, 2, 3, stream_id='abababababababababababababababab')
    client.json.assert_called_with('/point?x=1&y=2&sequence=3&stream_id=abababababababababababababababab')
