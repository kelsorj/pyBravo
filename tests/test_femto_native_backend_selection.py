"""Explicit converter selection and frame-bound evidence; no hardware is opened."""
from __future__ import annotations

import builtins
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from experimental.femto_macos import conversion_backend as backend
from experimental.femto_macos import live_runtime, live_view


def test_shared_input_helpers_import_in_a_clean_process_without_docker_modules():
    script = '''
import builtins
original = builtins.__import__
def checked(name, *args, **kwargs):
    if name in {'experimental.femto_macos.live_converter',
                'experimental.femto_macos.docker_transport',
                'experimental.femto_macos.runtime_cache',
                'experimental.femto_macos.offline_depth'}:
        raise AssertionError('Shared input helper imported a Docker implementation')
    return original(name, *args, **kwargs)
builtins.__import__ = checked
from experimental.femto_macos.conversion_input import load_unit_calibration, prepare_live_frame
assert callable(load_unit_calibration) and callable(prepare_live_frame)
'''
    result = subprocess.run([sys.executable, '-B', '-c', script],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def blocked_docker_imports(monkeypatch):
    original = builtins.__import__
    touched = []

    def checked(name, *args, **kwargs):
        if name in {'experimental.femto_macos.live_converter',
                    'experimental.femto_macos.docker_transport',
                    'experimental.femto_macos.runtime_cache'}:
            touched.append(name)
            raise AssertionError('Native selection tried to import Docker conversion')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', checked)
    return touched


def test_native_selection_imports_only_native_implementation_and_forwards_exact_options(tmp_path, monkeypatch):
    converter = Mock(return_value=object())
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.native_converter',
                        SimpleNamespace(NativeDepthConverter=converter))
    touched = blocked_docker_imports(monkeypatch)
    stop = threading.Event()
    result = backend.create_converter('native', tmp_path / 'nvram', 'UNIT', tmp_path / 'sdk', tmp_path / 'work',
                                      mode='wfov-binned', cancel_event=stop, native_profile_dir=tmp_path / 'profile')
    assert result is converter.return_value
    converter.assert_called_once_with(tmp_path / 'nvram', 'UNIT', tmp_path / 'sdk', tmp_path / 'work',
                                      mode='wfov-binned', cancel_event=stop, native_profile_dir=tmp_path / 'profile')
    assert touched == []


def test_missing_native_implementation_is_an_error_without_docker_fallback(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.native_converter', None)
    touched = blocked_docker_imports(monkeypatch)
    with pytest.raises(ModuleNotFoundError):
        backend.create_converter('native', tmp_path, 'UNIT', tmp_path, tmp_path,
                                 mode='nfov', cancel_event=threading.Event(), native_profile_dir=tmp_path)
    assert touched == []


def test_native_constructor_failure_never_falls_back(tmp_path, monkeypatch):
    native = Mock(side_effect=RuntimeError('profile not validated'))
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.native_converter',
                        SimpleNamespace(NativeDepthConverter=native))
    touched = blocked_docker_imports(monkeypatch)
    with pytest.raises(RuntimeError, match='profile not validated'):
        backend.create_converter('native', tmp_path, 'UNIT', tmp_path, tmp_path,
                                 mode='nfov', cancel_event=threading.Event(), native_profile_dir=tmp_path)
    native.assert_called_once()
    assert touched == []


@pytest.mark.parametrize('selected,profile,message', [
    ('auto', None, 'must be docker or native'),
    ('native', None, 'requires a native profile'),
    ('docker', 'unused-profile', 'requires the native conversion backend'),
])
def test_invalid_selection_fails_before_any_backend_import(tmp_path, monkeypatch, selected, profile, message):
    touched = blocked_docker_imports(monkeypatch)
    with pytest.raises(ValueError, match=message):
        backend.create_converter(selected, tmp_path, 'UNIT', tmp_path, tmp_path,
                                 mode='nfov', cancel_event=threading.Event(), native_profile_dir=profile)
    assert touched == []


def test_docker_selection_does_not_import_native_or_receive_native_options(tmp_path, monkeypatch):
    docker = Mock(return_value=object())
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.live_converter',
                        SimpleNamespace(LiveDepthConverter=docker))
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.native_converter', None)
    stop = threading.Event()
    result = backend.create_converter('docker', tmp_path, 'UNIT', tmp_path, tmp_path,
                                      mode='nfov', cancel_event=stop)
    assert result is docker.return_value
    docker.assert_called_once_with(tmp_path, 'UNIT', tmp_path, tmp_path, mode='nfov', cancel_event=stop)


def pair(preview):
    state = preview.state
    now_mono, now_wall = time.monotonic_ns(), time.time_ns()
    state.accept_hello({'serial': 'UNIT', 'depth_mode': 'wfov-binned'})
    ok, jpeg = cv2.imencode('.jpg', np.full((6, 8, 3), 100, np.uint8))
    assert ok
    state.accept_color(live_view.Packet(2, jpeg.tobytes(), 8, 6, 5, 1, now_mono, now_wall, 1))
    packet = live_view.Packet(1, b'raw sensor words', 8192, 290, 8, 1, now_mono, now_wall, 1)
    preview.pending = packet, state.generation
    return packet


def test_native_live_result_exposes_frame_bound_identity_without_importing_docker(tmp_path, monkeypatch):
    provenance = {'native_macos_depth_engine': True, 'native_profile_sha256': 'a' * 64,
                  'calibration_sha256': 'b' * 64, 'serial': 'UNIT', 'algorithm': {'revision': 1}}
    preview = live_view.LivePreview('UNIT', tmp_path, tmp_path, tmp_path, tmp_path / 'frames.sock',
                                    mode='wfov-binned', conversion_backend='native', native_profile_dir=tmp_path / 'profile')
    packet = pair(preview)

    class Native:
        def __init__(self, *args, **kwargs):
            self.provenance = provenance

        def start(self):
            pass

        def convert(self, payload, sequence):
            assert payload == packet.payload
            assert sequence == 1
            preview.stop.set()
            return {'depth_mm': np.full((512, 512), 500, np.uint16), 'valid': np.ones((512, 512), bool),
                    'amplitude': np.full((512, 512), 77, np.uint16), 'process_ms': 2.5}

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.native_converter',
                        SimpleNamespace(NativeDepthConverter=Native))
    touched = blocked_docker_imports(monkeypatch)
    preview._convert()
    # Subsequent converter mutations cannot relabel an already converted frame.
    provenance['algorithm']['revision'] = 2
    preview.state.converter_provenance['native_profile_sha256'] = 'c' * 64
    snapshot = preview.state.numeric_snapshot()
    metadata = json.loads(snapshot['metadata_json'].tobytes())
    assert metadata['conversion_backend'] == 'native'
    assert metadata['native_macos_depth_engine'] is True
    assert metadata['native_profile_sha256'] == 'a' * 64
    assert metadata['converter_provenance']['algorithm']['revision'] == 1
    assert metadata['converter_provenance']['calibration_sha256'] == 'b' * 64
    assert np.all(snapshot['depth_mm'] == 500)
    assert np.all(snapshot['amplitude'] == 77)
    metadata['converter_provenance']['algorithm']['revision'] = 3
    assert preview.state.snapshot(include_images=False)['converter_provenance']['algorithm']['revision'] == 1
    assert touched == []


@pytest.mark.parametrize('provenance', [{}, {'native_macos_depth_engine': False},
                                       {'native_macos_depth_engine': True},
                                       {'native_macos_depth_engine': True, 'native_profile_sha256': 'unidentified'}])
def test_native_start_must_confirm_native_execution_before_frames_are_accepted(tmp_path, monkeypatch, provenance):
    preview = live_view.LivePreview('UNIT', tmp_path, tmp_path, tmp_path, tmp_path / 'frames.sock',
                                    mode='wfov-binned', conversion_backend='native', native_profile_dir=tmp_path)
    pair(preview)
    native = Mock(provenance=provenance)
    constructor = Mock(return_value=native)
    monkeypatch.setitem(sys.modules, 'experimental.femto_macos.native_converter',
                        SimpleNamespace(NativeDepthConverter=constructor))
    monkeypatch.setattr(preview.stop, 'wait', lambda _delay: True)
    touched = blocked_docker_imports(monkeypatch)
    preview._convert()
    status = preview.state.snapshot(include_images=False)
    assert 'Native depth converter did not' in status['converter_error']
    assert not status['live']
    assert status['depth_sequence'] is None
    native.convert.assert_not_called()
    native.close.assert_called_once()
    assert touched == []


def test_managed_mode_change_preserves_native_backend_and_profile(tmp_path, monkeypatch):
    previews = []

    class Preview:
        def __init__(self, *args, **kwargs):
            previews.append(kwargs)
            self.state = SimpleNamespace(disconnected=Mock())
        def start(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(live_view, 'LivePreview', Preview)
    thread = Mock()
    thread.is_alive.return_value = False
    monkeypatch.setattr(live_runtime.threading, 'Thread', Mock(return_value=thread))
    monkeypatch.setattr(live_runtime.time, 'sleep', lambda _seconds: None)
    preview = live_runtime.ManagedPreview('UNIT', tmp_path, tmp_path, tmp_path, tmp_path / 'frames.sock',
                                          conversion_backend='native', native_profile_dir=tmp_path / 'profile')
    monkeypatch.setattr(preview, '_prepare_alignment', Mock())
    preview.control('start')
    result = preview.control('set_mode', 'nfov')
    assert result['conversion_backend'] == 'native'
    assert [item['mode'] for item in previews] == ['wfov-binned', 'wfov-binned', 'nfov']
    assert all(item['conversion_backend'] == 'native' and item['native_profile_dir'] == tmp_path / 'profile'
               for item in previews)


@pytest.mark.parametrize('managed', [False, True])
def test_cli_forwards_explicit_native_selection_without_starting_services(tmp_path, monkeypatch, managed):
    arguments = ['preview', 'serve', '--serial', 'UNIT', '--nvram', str(tmp_path), '--work', str(tmp_path),
                 '--socket', str(tmp_path / 'frames.sock'), '--conversion-backend', 'native',
                 '--native-profile-dir', str(tmp_path / 'profile')]
    if managed:
        arguments.append('--managed-capture')
    monkeypatch.setattr(sys, 'argv', arguments)
    constructor = Mock(return_value=object())
    monkeypatch.setattr(live_runtime if managed else live_view, 'ManagedPreview' if managed else 'LivePreview', constructor)
    monkeypatch.setattr(live_view, 'create_app', Mock(return_value='app'))
    monkeypatch.setattr(live_view, 'configure_logging', Mock())
    server = Mock()
    monkeypatch.setattr(live_view.uvicorn, 'run', server)
    touched = blocked_docker_imports(monkeypatch)
    live_view.main()
    assert constructor.call_args.kwargs['conversion_backend'] == 'native'
    assert constructor.call_args.kwargs['native_profile_dir'] == tmp_path / 'profile'
    server.assert_called_once_with('app', host='127.0.0.1', port=8127, access_log=False)
    assert touched == []


def test_cli_native_without_profile_fails_before_preview_construction(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['preview', 'serve', '--serial', 'UNIT', '--nvram', str(tmp_path),
                                    '--work', str(tmp_path), '--socket', str(tmp_path / 'frames.sock'),
                                    '--conversion-backend', 'native'])
    constructor = Mock()
    monkeypatch.setattr(live_view, 'LivePreview', constructor)
    with pytest.raises(SystemExit) as exc:
        live_view.main()
    assert exc.value.code == 2
    constructor.assert_not_called()
    assert 'requires a native profile directory' in capsys.readouterr().err
