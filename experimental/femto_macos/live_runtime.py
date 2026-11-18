"""User-session lifecycle for the two already-authorized Bolt capture modes.

The web process never gains privileges. The installed, fixed USB executable is
invoked through its existing noninteractive sudo rule; all other work stays here.
"""
from __future__ import annotations

import logging
import os
import select
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from experimental.femto_macos.conversion_backend import validate_backend
from experimental.femto_macos.depth_modes import get_mode

logger = logging.getLogger(__name__)
HELPERS = {
    'nfov': '/Library/PrivilegedHelperTools/org.pybravo.femto-live-capture',
    'wfov-binned': '/Library/PrivilegedHelperTools/org.pybravo.femto-wide-capture',
}


def capture_command(serial: str, mode: str) -> list[str]:
    get_mode(mode)
    command = ['/usr/bin/sudo', '-n', HELPERS[mode], '--serial', serial, '--fps', '15']
    if mode == 'wfov-binned':
        command += ['--depth-mode', mode]
    return command


class ManagedPreview:
    """Keep HTTP/UI alive while capture is stopped, restarted, or changes mode."""

    def __init__(self, serial: str, nvram: Path, sdk: Path, work: Path,
                 socket_path: Path, *, mode: str = 'wfov-binned',
                 conversion_backend: str = 'docker', native_profile_dir: Path | None = None):
        from experimental.femto_macos.live_view import LivePreview
        self._preview_type = LivePreview
        self.serial, self.nvram, self.sdk = serial, nvram, sdk
        self.work, self.socket_path, self.mode = work, socket_path, get_mode(mode).name
        validate_backend(conversion_backend, native_profile_dir)
        self.conversion_backend = conversion_backend
        self.native_profile_dir = Path(native_profile_dir) if native_profile_dir is not None else None
        self.lock = threading.RLock()
        self.preview = self._new_preview()
        self.capture = None
        self.relay_thread = None
        self.watchdog = None
        self.stop_event = threading.Event()
        self.running = False
        self.capture_restarts = 0

    def _new_preview(self):
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
        return self._preview_type(self.serial, self.nvram, self.sdk,
                                  self.work / ('session-' + stamp), self.socket_path, mode=self.mode,
                                  conversion_backend=self.conversion_backend, native_profile_dir=self.native_profile_dir)

    @property
    def state(self):
        return self.preview.state

    def _prepare_alignment(self):
        from experimental.femto_macos.factory_alignment import load_alignment, read_device_calibration
        directory = self.work / 'factory-alignment'
        try:
            load_alignment(directory, self.serial)
        except (OSError, ValueError, KeyError):
            try:
                read_device_calibration(self.serial, directory)
                load_alignment(directory, self.serial)
            except Exception as exc:
                logger.warning('Factory RGB calibration could not be read: %s', exc)

    def start(self):
        with self.lock:
            if self.running:
                return
            if self.watchdog and self.watchdog.is_alive():
                raise ValueError('Previous capture is still stopping; retry when USB has been released')
            if self.capture and self.capture.poll() is None:
                raise ValueError('Previous capture helper has not released USB yet')
            self.stop_event.clear()
            self._prepare_alignment()
            self.preview = self._new_preview()
            self.preview.start()
            self.running = True
            self.watchdog = threading.Thread(target=self._supervise_capture, daemon=True)
            self.watchdog.start()

    def _supervise_capture(self):
        preview, mode = self.preview, self.mode
        failures = 0
        while not self.stop_event.is_set():
            process = None
            try:
                log_path = preview.work / 'capture.stderr.log'
                with log_path.open('ab') as log:
                    process = subprocess.Popen(capture_command(self.serial, mode),
                                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                               stderr=log, cwd='/')
                    self.capture = process
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                        connection.settimeout(5)
                        connection.connect(str(self.socket_path))
                        descriptor = process.stdout.fileno()
                        os.set_blocking(descriptor, False)
                        while not self.stop_event.is_set():
                            if not select.select([descriptor], [], [], .25)[0]:
                                continue
                            try:
                                data = os.read(descriptor, 256 * 1024)
                            except BlockingIOError:
                                continue
                            if not data:
                                break
                            connection.sendall(data)
            except Exception as exc:
                if not self.stop_event.is_set():
                    self.capture_restarts += 1
                    preview.state.disconnected('Capture could not start: %s' % exc)
                    logger.warning('Managed capture failed: %s', exc)
            else:
                if not self.stop_event.is_set():
                    self.capture_restarts += 1
                    preview.state.disconnected('Capture ended; reconnecting automatically (see capture log)')
            finally:
                # Closing the pipe releases the native writer on every exit path,
                # including failed socket connection and interrupted relay writes.
                if process is not None:
                    process.stdout.close()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        logger.warning('Capture helper is still releasing the USB interface')
                        # Do not open another camera while this helper remains alive.
                        while process.poll() is None and not self.stop_event.wait(1):
                            pass
            failures += 1
            if self.stop_event.wait(min(30, 2 * failures)):
                break

    def close(self):
        with self.lock:
            if not self.running:
                return
            self.stop_event.set()
            # Closing ingestion breaks the relay and the native writer safely.
            self.preview.close()
            # The relay polls its pipe, so shutdown does not need to close a
            # buffered reader from another thread (which can block indefinitely).
            if self.watchdog:
                self.watchdog.join(timeout=8)
            self.state.disconnected('Capture stopped')
            self.running = False

    def control(self, action: str, depth_mode: str | None = None) -> dict:
        with self.lock:
            if action == 'set_mode':
                selected = get_mode(depth_mode).name
                if selected != self.mode:
                    self.close()
                    self.mode = selected
                    # USB re-enumerates when the old native connection closes.
                    time.sleep(2)
                self.start()
            elif action == 'start':
                self.start()
            elif action == 'stop':
                self.close()
            else:
                raise ValueError('Unsupported capture action')
            return {'running': self.running, 'depth_mode': self.mode,
                    'conversion_backend': self.conversion_backend,
                    'capture_restarts': self.capture_restarts, 'requested_fps': 15,
                    'supported_modes': list(HELPERS)}
