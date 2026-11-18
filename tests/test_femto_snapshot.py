"""Numeric camera evidence and its read-only HTTP transport."""
import hashlib
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from experimental.femto_macos import live_view as live


def packet(kind, sequence=1, mono=100_000_000_000, wall=1_000_000_000_000):
    ok, jpeg = cv2.imencode('.jpg', np.full((6, 8, 3), sequence, np.uint8))
    assert ok
    return live.Packet(kind, jpeg.tobytes() if kind == 2 else b'original-phase-words',
                       8, 6, 5 if kind == 2 else 8, sequence, mono, wall, 12345 + sequence)


@pytest.fixture
def paired(monkeypatch):
    clock = SimpleNamespace(mono=100., wall=1000.)
    monkeypatch.setattr(live, 'time', SimpleNamespace(monotonic=lambda: clock.mono, time=lambda: clock.wall))
    state = live.PreviewState('TEST-CAMERA', mode='wfov-binned')
    state.accept_hello({'serial': 'TEST-CAMERA', 'depth_mode': 'wfov-binned'})
    state.accept_color(packet(2))
    state.accept_depth(packet(1), np.full((512, 512), 420, np.uint16), 3.5,
                       np.full((512, 512), 801, np.uint16))
    return state, clock


def test_numeric_snapshot_keeps_sensor_arrays_and_exact_pair_metadata(paired):
    state, _ = paired
    state.accept_color(packet(2, sequence=2, mono=100_080_000_000))
    state.accept_color(packet(2, sequence=3, mono=100_300_000_000))
    depth = packet(1, sequence=2, mono=100_100_000_000)
    state.accept_depth(depth, np.full((512, 512), 600, np.uint16), 4,
                       np.full((512, 512), 902, np.uint16))

    arrays = state.numeric_snapshot()
    metadata = json.loads(arrays['metadata_json'].tobytes())

    assert arrays['depth_mm'].dtype == np.uint16
    assert np.all(arrays['depth_mm'] == 600)
    assert np.all(arrays['amplitude'] == 902)
    assert arrays['rgb_jpeg'].tobytes() == packet(2, sequence=2).payload
    assert metadata['depth_sequence'] == 2
    assert metadata['color_sequence'] == 2
    assert metadata['pair_delta_ms'] == 20
    assert metadata['depth_host_monotonic_ns'] == depth.host_monotonic_ns
    assert metadata['depth_captured_at'] == 1000
    assert metadata['color_captured_at'] == 1000
    assert metadata['depth_sdk_timestamp_raw'] == depth.sdk_timestamp_raw
    assert metadata['raw_sha256'] == hashlib.sha256(depth.payload).hexdigest()
    assert metadata['depth_quantity'] == 'axial_z'
    assert metadata['depth_aligned_to_color'] is False
    assert metadata['depth_units'] == 'mm'
    assert metadata['schema_version'] == 1
    assert 'rgb_jpeg' not in metadata
    assert 'depth_jpeg' not in metadata


def test_arrays_are_isolated_from_inputs_and_previous_snapshots(paired):
    state, _ = paired
    depth = np.full((512, 512), 700, np.uint16)
    amplitude = np.full((512, 512), 999, np.uint16)
    state.accept_depth(packet(1, sequence=2), depth, 2, amplitude)
    depth[:] = 0
    amplitude[:] = 0
    first = state.numeric_snapshot()
    first['depth_mm'][:] = 1
    first['amplitude'][:] = 1
    first['rgb_jpeg'][:] = 0
    second = state.numeric_snapshot()
    assert np.all(second['depth_mm'] == 700)
    assert np.all(second['amplitude'] == 999)
    assert second['rgb_jpeg'].tobytes() == packet(2).payload


@pytest.mark.parametrize('shape,dtype', [((576, 640), np.uint16), ((512, 512), np.float32)])
def test_amplitude_requires_depth_grid_and_uint16(paired, shape, dtype):
    state, _ = paired
    with pytest.raises(ValueError, match='Amplitude'):
        state.accept_depth(packet(1, sequence=2), np.ones((512, 512), np.uint16), 1,
                           np.ones(shape, dtype))
    assert json.loads(state.numeric_snapshot()['metadata_json'].tobytes())['depth_sequence'] == 1


def test_missing_amplitude_is_explicitly_absent(paired):
    state, _ = paired
    state.accept_depth(packet(1, sequence=2), np.ones((512, 512), np.uint16), 1)
    assert 'amplitude' not in state.numeric_snapshot()


@pytest.mark.parametrize('failure', ['stale', 'disconnected', 'converter', 'unpaired', 'future'])
def test_numeric_snapshot_refuses_untrustworthy_pair(paired, failure):
    state, clock = paired
    if failure == 'stale':
        clock.mono += 2
        clock.wall += 2
    elif failure == 'disconnected':
        state.disconnected('lost USB')
    elif failure == 'converter':
        state.converter_error = 'timeout'
    elif failure == 'unpaired':
        state.colors.clear()
        state.accept_color(packet(2, sequence=2, mono=101_000_000_000))
    else:
        state.accept_depth(replace(packet(1, sequence=2), host_wall_ns=1_002_000_000_000),
                           np.ones((512, 512), np.uint16), 1)
    with pytest.raises(ValueError, match='fresh paired'):
        state.numeric_snapshot()


def preview_for(state, **extra):
    return SimpleNamespace(state=state, start=Mock(), close=Mock(), **extra)


def test_snapshot_route_returns_pickle_free_npz_and_never_caches(paired):
    state, _ = paired
    with TestClient(live.create_app(preview_for(state))) as client:
        response = client.get('/snapshot.npz')
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        with np.load(io.BytesIO(response.content), allow_pickle=False) as archive:
            assert archive['depth_mm'].shape == (512, 512)
            assert archive['amplitude'][0, 0] == 801
            assert json.loads(archive['metadata_json'].tobytes())['serial'] == 'TEST-CAMERA'
        state.disconnected('lost USB')
        assert client.get('/snapshot.npz').status_code == 503


@pytest.mark.parametrize('body', [{'action': 'erase'}, {'action': 'set_mode'},
                                {'action': 'set_mode', 'depth_mode': 'wfov-unbinned'}])
def test_control_route_rejects_unapproved_or_incomplete_requests(paired, body):
    control = Mock()
    with TestClient(live.create_app(preview_for(paired[0], control=control))) as client:
        assert client.post('/control', json=body).status_code == 422
    control.assert_not_called()


def test_control_route_calls_managed_lifecycle_and_reports_validation_errors(paired):
    control = Mock(return_value={'running': True})
    with TestClient(live.create_app(preview_for(paired[0], control=control))) as client:
        response = client.post('/control', json={'action': 'set_mode', 'depth_mode': 'nfov'})
        assert response.json() == {'running': True}
        control.assert_called_once_with('set_mode', 'nfov')
        control.side_effect = ValueError('unsupported')
        assert client.post('/control', json={'action': 'start'}).status_code == 422


def test_unmanaged_capture_and_missing_calibration_have_explicit_responses(paired):
    with TestClient(live.create_app(preview_for(paired[0]))) as client:
        assert client.post('/control', json={'action': 'start'}).status_code == 409
        assert client.get('/calibration').json()['status'] == 'unavailable'
        assert client.post('/calibration').status_code == 409


def test_calibration_route_reviews_specific_runs_and_propagates_errors(paired):
    calibration = SimpleNamespace(status=Mock(return_value={'status': 'complete'}),
                                  start=Mock(return_value={'status': 'running'}))
    with TestClient(live.create_app(preview_for(paired[0]), calibration)) as client:
        assert client.get('/calibration?run_id=previous').json()['status'] == 'complete'
        calibration.status.assert_called_once_with('previous')
        assert client.post('/calibration').json()['status'] == 'running'
        calibration.status.side_effect = ValueError('Unknown calibration run')
        calibration.start.side_effect = ValueError('Camera is stopped')
        assert client.get('/calibration?run_id=missing').status_code == 404
        assert client.post('/calibration').status_code == 409


def test_registered_preview_uses_factory_projection_and_keeps_native_snapshot_unaligned(paired):
    state, _ = paired
    rays = np.zeros((512, 512, 3))
    state.geometry = SimpleNamespace(ray_grid=Mock(return_value=(rays, np.ones((512, 512), bool))),
                                     provenance=lambda: {'serial': 'TEST-CAMERA'})
    register = Mock(return_value={'color_in_depth_bgr': np.full((512, 512, 3), 42, np.uint8)})
    state.alignment = SimpleNamespace(register=register, provenance=lambda: {'serial': 'TEST-CAMERA'})
    with TestClient(live.create_app(preview_for(state))) as client:
        response = client.get('/registered.jpg')
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
        assert image.shape == (512, 512, 3)
        assert image[0, 0].tolist() == [42, 42, 42]
        assert client.get('/registered.jpg').content == response.content
        register.assert_called_once()
        metadata = json.loads(state.numeric_snapshot()['metadata_json'].tobytes())
        assert metadata['depth_aligned_to_color'] is False
        state.disconnected('lost USB')
        assert client.get('/registered.jpg').status_code == 503


def test_registration_rejects_camera_change_during_projection(paired):
    state, _ = paired
    state.geometry = SimpleNamespace(ray_grid=lambda: (np.zeros((512, 512, 3)), None))
    def interrupted_registration(*args):
        state.disconnected('camera changed')
        return {'color_in_depth_bgr': np.zeros((512, 512, 3), np.uint8)}
    state.alignment = SimpleNamespace(register=interrupted_registration)
    with pytest.raises(ValueError, match='changed during'):
        state.registered_image()


def test_registration_requires_factory_geometry_and_alignment(paired):
    with TestClient(live.create_app(preview_for(paired[0]))) as client:
        assert client.get('/registered.jpg').status_code == 503


def test_reconnection_cannot_reuse_old_image_identity_when_sequence_restarts(paired):
    state, _ = paired
    original_id = json.loads(state.numeric_snapshot()['metadata_json'].tobytes())['stream_id']
    state.disconnected('reconnect')
    state.accept_hello({'serial': 'TEST-CAMERA', 'depth_mode': 'wfov-binned'})
    state.accept_color(packet(2))
    state.accept_depth(packet(1), np.full((512, 512), 900, np.uint16), 1)
    current_id = json.loads(state.numeric_snapshot()['metadata_json'].tobytes())['stream_id']
    assert current_id != original_id
    with TestClient(live.create_app(preview_for(state))) as client:
        old = client.get('/point', params={'x': 1, 'y': 1, 'sequence': 1, 'stream_id': original_id})
        assert old.status_code == 409
        new = client.get('/point', params={'x': 1, 'y': 1, 'sequence': 1, 'stream_id': current_id})
        assert new.status_code == 200
        assert new.json()['z_mm'] == 900
