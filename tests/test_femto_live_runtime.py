"""Camera lifecycle tests never invoke USB, sudo or Docker."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from experimental.femto_macos import live_runtime as runtime
from experimental.femto_macos import live_view


@pytest.mark.parametrize('mode,path,extra', [
    ('nfov', 'org.pybravo.femto-live-capture', []),
    ('wfov-binned', 'org.pybravo.femto-wide-capture', ['--depth-mode', 'wfov-binned']),
])
def test_capture_command_is_the_exact_noninteractive_authorized_15fps_command(mode, path, extra):
    assert runtime.capture_command('TEST', mode) == [
        '/usr/bin/sudo', '-n', '/Library/PrivilegedHelperTools/' + path,
        '--serial', 'TEST', '--fps', '15', *extra]


def test_unapproved_mode_is_rejected_without_launch():
    with pytest.raises(ValueError):
        runtime.capture_command('TEST', 'wfov-unbinned')


@pytest.fixture
def managed(tmp_path, monkeypatch):
    events = []
    class Preview:
        def __init__(self, serial, nvram, sdk, work, socket_path, *, mode,
                     conversion_backend, native_profile_dir):
            self.mode, self.work = mode, work
            self.conversion_backend, self.native_profile_dir = conversion_backend, native_profile_dir
            self.state = SimpleNamespace(disconnected=Mock())
        def start(self):
            self.work.mkdir(parents=True, exist_ok=True)
            events.append(('start', self.mode))
        def close(self):
            events.append(('close', self.mode))
    monkeypatch.setattr(live_view, 'LivePreview', Preview)
    thread = Mock()
    thread.is_alive.return_value = False
    monkeypatch.setattr(runtime.threading, 'Thread', Mock(return_value=thread))
    monkeypatch.setattr(runtime.time, 'sleep', lambda duration: events.append(('sleep', duration)))
    preview = runtime.ManagedPreview('TEST', tmp_path / 'nvram', tmp_path / 'sdk', tmp_path / 'work',
                                     tmp_path / 'capture.sock')
    monkeypatch.setattr(preview, '_prepare_alignment', Mock())
    return SimpleNamespace(preview=preview, events=events, thread=thread)


def test_start_is_idempotent_and_stop_keeps_state_accessible(managed):
    result = managed.preview.control('start')
    active_state = managed.preview.state
    managed.preview.control('start')
    stopped = managed.preview.control('stop')
    assert result['running'] is True
    assert result['requested_fps'] == 15
    assert stopped['running'] is False
    assert managed.events == [('start', 'wfov-binned'), ('close', 'wfov-binned')]
    assert managed.preview.state is active_state
    active_state.disconnected.assert_called_once_with('Capture stopped')
    managed.thread.join.assert_called_once_with(timeout=8)


def test_mode_change_releases_camera_before_starting_new_mode(managed):
    managed.preview.control('start')
    result = managed.preview.control('set_mode', 'nfov')
    assert result['depth_mode'] == 'nfov'
    assert result['running'] is True
    assert managed.events == [('start', 'wfov-binned'), ('close', 'wfov-binned'),
                              ('sleep', 2), ('start', 'nfov')]


def test_selecting_active_mode_does_not_disrupt_capture(managed):
    managed.preview.control('start')
    managed.preview.control('set_mode', 'wfov-binned')
    assert managed.events == [('start', 'wfov-binned')]


def test_invalid_control_leaves_existing_camera_running(managed):
    managed.preview.control('start')
    with pytest.raises(ValueError):
        managed.preview.control('set_mode', 'invalid')
    with pytest.raises(ValueError, match='Unsupported capture action'):
        managed.preview.control('erase')
    assert managed.preview.running is True
    assert managed.events == [('start', 'wfov-binned')]


def test_stop_before_start_is_safe_and_does_not_touch_hardware(managed):
    assert managed.preview.control('stop')['running'] is False
    assert managed.events == []


def test_capture_connection_failure_closes_child_stdout_before_retry(managed, monkeypatch, caplog):
    managed.preview.control('start')
    process = Mock()
    process.poll.return_value = 0
    monkeypatch.setattr(runtime.subprocess, 'Popen', Mock(return_value=process))
    connection = Mock()
    connection.connect.side_effect = OSError('socket unavailable')
    socket_context = Mock()
    socket_context.__enter__ = Mock(return_value=connection)
    socket_context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(runtime.socket, 'socket', Mock(return_value=socket_context))
    stop = Mock()
    stop.is_set.return_value = False
    stop.wait.return_value = True
    managed.preview.stop_event = stop

    managed.preview._supervise_capture()

    process.stdout.close.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)
    assert 'socket unavailable' in managed.preview.state.disconnected.call_args.args[0]
    assert managed.preview.capture_restarts == 1
    assert 'Managed capture failed: socket unavailable' in caplog.text


def test_intentional_stop_during_connect_does_not_report_a_capture_failure(managed, monkeypatch, caplog):
    managed.preview.control('start')
    process = Mock()
    monkeypatch.setattr(runtime.subprocess, 'Popen', Mock(return_value=process))
    def stopped_connection(*args):
        managed.preview.stop_event.set()
        raise OSError('socket closed by requested stop')
    connection = Mock()
    connection.connect.side_effect = stopped_connection
    socket_context = Mock(__enter__=Mock(return_value=connection), __exit__=Mock(return_value=False))
    monkeypatch.setattr(runtime.socket, 'socket', Mock(return_value=socket_context))

    managed.preview._supervise_capture()

    process.stdout.close.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)
    assert managed.preview.capture_restarts == 0
    managed.preview.state.disconnected.assert_not_called()
    assert 'Managed capture failed' not in caplog.text


def test_capture_stops_even_when_native_helper_produces_no_frames(managed, monkeypatch):
    managed.preview.control('start')
    process = Mock()
    process.stdout.fileno.return_value = 42
    monkeypatch.setattr(runtime.subprocess, 'Popen', Mock(return_value=process))
    connection = Mock()
    socket_context = Mock(__enter__=Mock(return_value=connection), __exit__=Mock(return_value=False))
    monkeypatch.setattr(runtime.socket, 'socket', Mock(return_value=socket_context))
    set_blocking = Mock()
    monkeypatch.setattr(runtime.os, 'set_blocking', set_blocking)
    monkeypatch.setattr(runtime.select, 'select', Mock(return_value=([], [], [])))
    stop = Mock()
    stop.is_set.side_effect = [False, False, True, True]
    stop.wait.return_value = True
    managed.preview.stop_event = stop

    managed.preview._supervise_capture()

    set_blocking.assert_called_once_with(42, False)
    process.stdout.close.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)
    connection.sendall.assert_not_called()


def test_restart_waits_for_old_capture_thread_and_usb_owner_to_release(managed):
    managed.preview.control('start')
    managed.preview.control('stop')
    managed.thread.is_alive.return_value = True
    with pytest.raises(ValueError, match='still stopping'):
        managed.preview.control('start')
    managed.thread.is_alive.return_value = False
    managed.preview.capture = Mock()
    managed.preview.capture.poll.return_value = None
    with pytest.raises(ValueError, match='not released USB'):
        managed.preview.control('start')
    assert managed.events == [('start', 'wfov-binned'), ('close', 'wfov-binned')]


def test_alignment_cache_is_used_without_any_usb_request(managed, monkeypatch):
    from experimental.femto_macos import factory_alignment
    load, read = Mock(), Mock()
    monkeypatch.setattr(factory_alignment, 'load_alignment', load)
    monkeypatch.setattr(factory_alignment, 'read_device_calibration', read)
    runtime.ManagedPreview._prepare_alignment(managed.preview)
    load.assert_called_once_with(managed.preview.work / 'factory-alignment', 'TEST')
    read.assert_not_called()


def test_missing_alignment_cache_is_read_then_verified_before_capture(managed, monkeypatch):
    from experimental.femto_macos import factory_alignment
    load, read = Mock(side_effect=[FileNotFoundError(), object()]), Mock()
    monkeypatch.setattr(factory_alignment, 'load_alignment', load)
    monkeypatch.setattr(factory_alignment, 'read_device_calibration', read)
    runtime.ManagedPreview._prepare_alignment(managed.preview)
    read.assert_called_once_with('TEST', managed.preview.work / 'factory-alignment')
    assert load.call_count == 2


def test_factory_read_failure_leaves_native_capture_available(managed, monkeypatch, caplog):
    from experimental.femto_macos import factory_alignment
    monkeypatch.setattr(factory_alignment, 'load_alignment', Mock(side_effect=ValueError('bad cache')))
    monkeypatch.setattr(factory_alignment, 'read_device_calibration', Mock(side_effect=OSError('not connected')))
    runtime.ManagedPreview._prepare_alignment(managed.preview)
    assert 'not connected' in caplog.text
