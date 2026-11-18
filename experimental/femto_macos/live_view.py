"""Local live RGB/depth preview fed by the native Bolt USB helper.

The web server and converter run as the logged-in user. Only the USB helper
needs administrator access on macOS; a private Unix socket separates them.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import os
import socket
import struct
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from experimental.femto_macos.conversion_backend import (
    CONVERSION_BACKENDS,
    FrameRejectedError,
    create_converter,
    validate_backend,
)
from experimental.femto_macos.depth_modes import SUPPORTED_MODES, get_mode
from pybravo.logging_config import configure_logging

logger = logging.getLogger(__name__)
HEADER = struct.Struct('<8sIIIIIIQQQQ')
MAX_PAYLOAD = 16 * 1024 * 1024


@dataclass(frozen=True)
class Packet:
    kind: int
    payload: bytes
    width: int
    height: int
    sdk_format: int
    sequence: int
    host_monotonic_ns: int
    host_wall_ns: int
    sdk_timestamp_raw: int


def _read_exact(stream: BinaryIO, count: int, *, clean_eof: bool = False) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < count:
        piece = stream.read(count - len(chunks))
        if not piece:
            if not chunks and clean_eof:
                return None
            raise ValueError('Truncated camera packet')
        chunks.extend(piece)
    return bytes(chunks)


def read_packet(stream: BinaryIO, *, mode: str = 'nfov') -> Packet | None:
    geometry = get_mode(mode)
    header = _read_exact(stream, HEADER.size, clean_eof=True)
    if header is None:
        return None
    magic, kind, length, width, height, fmt, flags, seq, mono, wall, sdk = HEADER.unpack(header)
    if magic != b'FBLIVE01' or kind not in (0, 1, 2) or flags != 0:
        raise ValueError('Unsupported native camera packet')
    if not 0 < length <= (65536 if kind == 0 else MAX_PAYLOAD):
        raise ValueError('Camera packet exceeds its size bound')
    if kind == 1 and (width, height, fmt, length) != (
            geometry.transport_width, geometry.transport_height, 8, geometry.transport_bytes):
        raise ValueError('Unsupported raw depth transport')
    if kind == 2 and (not 0 < width <= 4096 or not 0 < height <= 3072 or width * height > 10_000_000):
        raise ValueError('Unsupported RGB dimensions')
    if kind != 0 and (mono == 0 or wall == 0 or seq == 0):
        raise ValueError('Camera frames require counters and host timestamps')
    payload = _read_exact(stream, length)
    assert payload is not None
    return Packet(kind, payload, width, height, fmt, seq, mono, wall, sdk)


def decode_color(packet: Packet) -> bytes:
    """Decode only RGB-sensor transports; never substitute infrared."""
    if packet.kind != 2:
        raise ValueError('RGB preview requires the color sensor')
    width, height = packet.width, packet.height
    if not 0 < width <= 4096 or not 0 < height <= 3072 or width * height > 10_000_000:
        raise ValueError('RGB dimensions exceed the preview bound')
    data = np.frombuffer(packet.payload, dtype=np.uint8)
    if packet.sdk_format == 5:  # OB_FORMAT_MJPG
        image = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if image is None or image.shape != (height, width, 3):
            raise ValueError('RGB JPEG does not match its declared dimensions')
        return packet.payload
    if packet.sdk_format == 0:  # OB_FORMAT_YUYV
        if width % 2 or data.size != width * height * 2:
            raise ValueError('Malformed YUYV color frame')
        image = cv2.cvtColor(data.reshape(height, width, 2), cv2.COLOR_YUV2BGR_YUYV)
    elif packet.sdk_format in (22, 23):  # RGB / BGR
        if data.size != width * height * 3:
            raise ValueError('Malformed color frame')
        image = data.reshape(height, width, 3)
        if packet.sdk_format == 22:
            image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
    else:
        raise ValueError(f'Unsupported RGB transport format {packet.sdk_format}')
    ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ValueError('RGB JPEG encoding failed')
    return encoded.tobytes()


class PreviewState:
    def __init__(self, serial: str, stale_after_s: float = 2.0, max_pair_delta_ms: float = 100.0,
                 *, mode: str = 'nfov', conversion_backend: str = 'docker'):
        if not serial or not math.isfinite(stale_after_s) or stale_after_s <= 0:
            raise ValueError('Serial and positive freshness threshold are required')
        if not math.isfinite(max_pair_delta_ms) or max_pair_delta_ms <= 0:
            raise ValueError('Positive pairing tolerance required')
        self.serial, self.stale_after_s, self.max_pair_delta_ms = serial, stale_after_s, max_pair_delta_ms
        self.mode = get_mode(mode)
        self.lock = threading.RLock()
        self.colors: deque = deque(maxlen=24)
        self.depth = None
        self.depth_history: deque = deque(maxlen=8)
        self.connected = False
        self.generation = 0
        self.stream_id = uuid.uuid4().hex
        self.hello: dict = {}
        self.error: str | None = 'Waiting for the native camera capture helper'
        self.converter_ready = False
        self.converter_error: str | None = None
        if conversion_backend not in CONVERSION_BACKENDS:
            raise ValueError('Depth conversion backend must be docker or native')
        self.conversion_backend = conversion_backend
        self.converter_provenance = {}
        self.depth_provenance = {}
        self.dropped_depth = 0
        self.rejected_depth = 0
        self.last_rejected_reason = None
        self.converter_restarts = 0
        self.conversion_timings = {}
        self.transport_encoding = 'raw'
        self._color_seq = 0
        self._depth_seq = 0
        self._depth_arrivals: deque = deque(maxlen=60)
        self._cache = None
        self.geometry = None
        self._coverage_cache = None
        self.alignment = None
        self._ray_grid = None
        self._registration_cache = None

    def accept_hello(self, hello: dict) -> None:
        if not isinstance(hello, dict) or hello.get('serial') != self.serial:
            raise ValueError('Live capture and calibration camera identities disagree')
        if hello.get('depth_mode', 'nfov') != self.mode.name:
            raise ValueError('Capture and converter depth modes disagree')
        profile = hello.get('depth_profile')
        if profile is not None and (not isinstance(profile, dict) or (
                profile.get('width'), profile.get('height'), profile.get('sdk_format')) != (
                self.mode.transport_width, self.mode.transport_height, 8)):
            raise ValueError('Capture transport profile does not match the selected depth mode')
        with self.lock:
            self.hello = hello
            self.connected = True
            self.generation += 1
            self.stream_id = uuid.uuid4().hex
            self.error = None
            self.colors.clear()
            self.depth = None
            self.depth_provenance = {}
            self.depth_history.clear()
            self._color_seq = self._depth_seq = 0
            self._depth_arrivals.clear()
            self._cache = None
            self._coverage_cache = None

    def accept_color(self, packet: Packet) -> None:
        jpeg = decode_color(packet)
        with self.lock:
            if not self.connected:
                raise ValueError('Color frame arrived before camera identity')
            if packet.sequence <= self._color_seq:
                raise ValueError('Color sequence did not advance')
            self._color_seq = packet.sequence
            self.colors.append((packet, jpeg, time.monotonic()))

    def accept_depth(self, packet: Packet, depth_mm: np.ndarray, process_ms: float,
                     amplitude: np.ndarray | None = None, *, provenance: dict | None = None) -> None:
        values = np.asarray(depth_mm)
        if packet.kind != 1 or values.shape != (self.mode.height, self.mode.width) or values.dtype != np.uint16:
            raise ValueError('Expected native uint16 %s by %s depth' % (self.mode.width, self.mode.height))
        if not math.isfinite(process_ms) or process_ms < 0:
            raise ValueError('Invalid conversion timing')
        if amplitude is not None and (amplitude.shape != values.shape or amplitude.dtype != np.uint16):
            raise ValueError('Amplitude must share the native uint16 depth grid')
        with self.lock:
            if not self.connected:
                raise ValueError('Depth arrived before camera identity')
            if packet.sequence <= self._depth_seq:
                raise ValueError('Depth sequence did not advance')
            self._depth_seq = packet.sequence
            self.depth = (packet, values.copy(), process_ms, time.monotonic(),
                          amplitude.copy() if amplitude is not None else None)
            self.depth_provenance = deepcopy(self.converter_provenance if provenance is None else provenance)
            self.depth_history.append(self.depth)
            self._depth_arrivals.append(time.monotonic())
            self._cache = None

    def disconnected(self, reason: str) -> None:
        with self.lock:
            self.connected = False
            self.generation += 1
            self.error = reason

    def snapshot(self, max_mm: int = 800, include_images: bool = True) -> dict:
        if max_mm not in (800, 2000, 6000):
            raise ValueError('Unsupported display range')
        with self.lock:
            now = time.monotonic()
            depth = self.depth
            color = None
            pair_ms = None
            pair_tolerance = self.max_pair_delta_ms
            rates = [self.hello.get(name, {}).get('fps') for name in ('depth_profile', 'color_profile')]
            if all(isinstance(rate, (int, float)) and math.isfinite(rate) and rate > 0 for rate in rates):
                # Half the slower sensor period plus bounded callback jitter.
                # This still describes host arrival, never claimed exposure sync.
                pair_tolerance = min(pair_tolerance, 500.0 / min(rates) + 10.0)
            if depth is not None and self.colors:
                color = min(self.colors, key=lambda c: abs(c[0].host_monotonic_ns - depth[0].host_monotonic_ns))
                pair_ms = abs(color[0].host_monotonic_ns - depth[0].host_monotonic_ns) / 1e6
                if pair_ms > pair_tolerance:
                    color = None
            elif self.colors:
                color = self.colors[-1]
            wall = time.time()
            depth_age = max(now - depth[3], wall - depth[0].host_wall_ns / 1e9) if depth else None
            color_age = max(now - color[2], wall - color[0].host_wall_ns / 1e9) if color else None
            fresh = bool(self.connected and depth and color and depth_age < self.stale_after_s
                         and color_age < self.stale_after_s
                         and depth[0].host_wall_ns / 1e9 <= wall + 1
                         and color[0].host_wall_ns / 1e9 <= wall + 1
                         and self.converter_error is None)
            rate = ((len(self._depth_arrivals) - 1) / (self._depth_arrivals[-1] - self._depth_arrivals[0])
                    if len(self._depth_arrivals) > 1 and self._depth_arrivals[-1] > self._depth_arrivals[0] else None)
            provenance = deepcopy(self.depth_provenance if depth else self.converter_provenance)
            result = {'serial': self.serial, 'live': fresh, 'connected': self.connected,
                      'depth_mode': self.mode.name, 'depth_label': self.mode.label,
                      'depth_width': self.mode.width, 'depth_height': self.mode.height,
                      'depth_fov_deg': [self.mode.hfov_deg, self.mode.vfov_deg],
                      'minimum_specified_distance_mm': self.mode.min_distance_mm,
                      'converter_ready': self.converter_ready, 'converter_error': self.converter_error,
                      'conversion_backend': self.conversion_backend,
                      'converter_provenance': provenance,
                      'native_macos_depth_engine': provenance.get('native_macos_depth_engine'),
                      'native_profile_sha256': provenance.get('native_profile_sha256'),
                      'error': self.error, 'generation': self.generation, 'stream_id': self.stream_id, 'profiles': self.hello,
                      'depth_sequence': depth[0].sequence if depth else None,
                      'color_sequence': color[0].sequence if color else None,
                      'depth_age_s': depth_age, 'color_age_s': color_age, 'pair_delta_ms': pair_ms,
                      'pairing_tolerance_ms': pair_tolerance,
                      'depth_fps': rate if fresh else 0.0, 'dropped_depth': self.dropped_depth,
                      'rejected_depth': self.rejected_depth, 'last_rejected_reason': self.last_rejected_reason,
                      'converter_restarts': self.converter_restarts,
                      'conversion_timings_ms': self.conversion_timings, 'transport_encoding': self.transport_encoding,
                      'process_ms': depth[2] if depth else None,
                      'color_registered_to_depth': False, 'hardware_sync_verified': False,
                      'registration_available': self.alignment is not None,
                      'pairing': 'Nearest host arrival time; separate native sensor views',
                      'rgb_jpeg': None, 'depth_jpeg': None}
            if depth:
                values = depth[1]
                from experimental.femto_macos.depth_quality import coverage
                coverage_key = (self.generation, depth[0].sequence)
                if self._coverage_cache is None or self._coverage_cache[0] != coverage_key:
                    self._coverage_cache = (coverage_key, coverage(values, self.mode.name))
                result.update(self._coverage_cache[1])
                if include_images:
                    key = (depth[0].sequence, self.generation, max_mm)
                    if self._cache is None or self._cache[0] != key:
                        scaled = np.uint8(np.clip((values.astype(float) - 150) / (max_mm - 150), 0, 1) * 255)
                        image = cv2.applyColorMap(scaled, cv2.COLORMAP_TURBO)
                        image[values == 0] = 0
                        ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 85])
                        if not ok:
                            raise ValueError('Depth JPEG encoding failed')
                        self._cache = (key, base64.b64encode(encoded).decode())
                    result['depth_jpeg'] = self._cache[1]
            if color and include_images:
                result['rgb_jpeg'] = base64.b64encode(color[1]).decode()
            return result

    def registered_image(self) -> bytes:
        """Project actual RGB into depth coordinates using this device's factory data."""
        with self.lock:
            metadata = self.snapshot(include_images=False)
            if not metadata['live'] or self.alignment is None or self.geometry is None:
                raise ValueError('Fresh paired frames and factory RGB calibration are required')
            depth = self.depth
            color = next(c for c in self.colors if c[0].sequence == metadata['color_sequence'])
            key = (self.generation, depth[0].sequence, color[0].sequence)
            if self._registration_cache is not None and self._registration_cache[0] == key:
                return self._registration_cache[1]
            values, jpeg = depth[1], color[1]
        if self._ray_grid is None:
            self._ray_grid = self.geometry.ray_grid()[0]
        rgb = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        registered = self.alignment.register(values, rgb, self._ray_grid)
        ok, output = cv2.imencode('.jpg', registered['color_in_depth_bgr'], [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise ValueError('Registered RGB encoding failed')
        result = output.tobytes()
        with self.lock:
            if self.connected and self.generation == key[0]:
                self._registration_cache = (key, result)
            else:
                raise ValueError('Camera changed during RGB registration')
        return result

    def numeric_snapshot(self) -> dict:
        """Return a consistent, fresh sensor pair, never a rendered depth image."""
        with self.lock:
            metadata = self.snapshot(include_images=False)
            if not metadata['live']:
                raise ValueError('A fresh paired RGB and depth frame is required')
            depth = self.depth
            color = next(c for c in self.colors if c[0].sequence == metadata['color_sequence'])
            metadata.update({
                'schema_version': 1, 'depth_units': 'mm', 'depth_aligned_to_color': False,
                'depth_captured_at': depth[0].host_wall_ns / 1e9,
                'color_captured_at': color[0].host_wall_ns / 1e9,
                'depth_host_monotonic_ns': depth[0].host_monotonic_ns,
                'color_host_monotonic_ns': color[0].host_monotonic_ns,
                'depth_sdk_timestamp_raw': depth[0].sdk_timestamp_raw,
                'color_sdk_timestamp_raw': color[0].sdk_timestamp_raw,
                'raw_sha256': hashlib.sha256(depth[0].payload).hexdigest(),
                'depth_quantity': 'axial_z',
            })
            if self.geometry is not None:
                metadata['factory_geometry'] = self.geometry.provenance()
            if self.alignment is not None:
                metadata['factory_alignment'] = self.alignment.provenance()
            metadata.pop('rgb_jpeg', None)
            metadata.pop('depth_jpeg', None)
            result = {'depth_mm': depth[1].copy(),
                      'rgb_jpeg': np.frombuffer(color[1], np.uint8).copy(),
                      'metadata_json': np.frombuffer(json.dumps(metadata, allow_nan=False).encode(), np.uint8)}
            if depth[4] is not None:
                result['amplitude'] = depth[4].copy()
            return result

    def point(self, x: int, y: int, sequence: int, stream_id: str | None = None) -> dict:
        with self.lock:
            if stream_id is not None and stream_id != self.stream_id:
                raise ValueError('Requested depth frame belongs to a previous camera stream')
            if not 0 <= x < self.mode.width or not 0 <= y < self.mode.height:
                raise ValueError('Pixel outside native depth image')
            selected = next((item for item in self.depth_history if item[0].sequence == sequence), None)
            if (not self.connected or selected is None or self.converter_error is not None
                    or selected[0].host_wall_ns / 1e9 > time.time() + 1
                    or max(time.monotonic() - selected[3], time.time() - selected[0].host_wall_ns / 1e9) >= self.stale_after_s):
                raise ValueError('Requested depth frame is no longer current')
            value = int(selected[1][y, x])
            from experimental.femto_macos.depth_quality import point_quality
            return {'x': x, 'y': y, 'sequence': sequence, 'z_mm': value if value else None, 'valid': value > 0,
                    **point_quality(x, y, selected, self.depth_history, self.geometry, self.mode.min_distance_mm)}


class LivePreview:
    def __init__(self, serial: str, nvram: Path, sdk: Path, work: Path, socket_path: Path,
                 *, mode: str = 'nfov', record_frames: int = 0,
                 conversion_backend: str = 'docker', native_profile_dir: Path | None = None):
        if type(record_frames) is not int or not 0 <= record_frames <= 32:
            raise ValueError('Diagnostic capture must be between 0 and 32 frames')
        validate_backend(conversion_backend, native_profile_dir)
        self.conversion_backend = conversion_backend
        self.native_profile_dir = Path(native_profile_dir) if native_profile_dir is not None else None
        self.state = PreviewState(serial, mode=mode, conversion_backend=conversion_backend)
        self.record_frames = record_frames
        self.recorded_frames = 0
        self.nvram, self.sdk, self.work, self.socket_path = nvram, sdk, work, socket_path
        self.stop = threading.Event()
        self.condition = threading.Condition()
        self.pending: tuple | None = None
        self.listener = None
        self.client = None
        self.converter = None
        self.threads = []

    def start(self):
        self.work.mkdir(parents=True, exist_ok=True)
        from experimental.femto_macos.factory_geometry import load_factory_geometry
        geometry = load_factory_geometry(self.nvram, self.state.mode.name)
        if geometry.serial != self.state.serial:
            raise ValueError('Factory geometry belongs to a different camera')
        self.state.geometry = geometry
        try:
            from experimental.femto_macos.factory_alignment import load_alignment
            self.state.alignment = load_alignment(self.work.parent / 'factory-alignment', self.state.serial)
        except (OSError, ValueError, KeyError) as exc:
            logger.info('Factory RGB registration is unavailable: %s', exc)
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            raise ValueError('Capture socket already exists; refusing to replace it')
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        self.listener.listen(1)
        self.listener.settimeout(0.5)
        for target in (self._ingest, self._convert):
            thread = threading.Thread(target=target, daemon=True)
            self.threads.append(thread)
            thread.start()

    def close(self):
        self.stop.set()
        with self.condition:
            self.condition.notify_all()
        for sock in (self.client, self.listener):
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
        for thread in self.threads:
            thread.join(timeout=10)
        if self.converter:
            self.converter.close()
        self.socket_path.unlink(missing_ok=True)

    def _ingest(self):
        while not self.stop.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.client = client
            client.settimeout(5)
            try:
                with client, client.makefile('rb') as stream:
                    first = read_packet(stream, mode=self.state.mode.name)
                    if first is None:
                        raise ValueError('Capture helper ended before sending camera identity')
                    if first.kind != 0:
                        raise ValueError('Capture stream must begin with camera identity')
                    self.state.accept_hello(json.loads(first.payload))
                    generation = self.state.generation
                    raw_sequence = 0
                    while not self.stop.is_set():
                        packet = read_packet(stream, mode=self.state.mode.name)
                        if packet is None:
                            break
                        if packet.kind == 2:
                            self.state.accept_color(packet)
                        elif packet.kind == 1:
                            if packet.sequence <= raw_sequence:
                                raise ValueError('Raw camera sequence did not advance')
                            raw_sequence = packet.sequence
                            if self.recorded_frames < self.record_frames:
                                stem = self.work / ('raw_live_%06d' % self.recorded_frames)
                                metadata_path = stem.with_suffix('.json')
                                with metadata_path.open('x') as metadata:
                                    try:
                                        with stem.with_suffix('.bin').open('xb') as output:
                                            output.write(packet.payload)
                                    except Exception:
                                        metadata_path.unlink()
                                        raise
                                    json.dump({
                                        'serial': self.state.serial, 'mode': self.state.mode.name,
                                        'sequence': packet.sequence, 'host_wall_ns': packet.host_wall_ns,
                                        'host_monotonic_ns': packet.host_monotonic_ns,
                                        'width': packet.width, 'height': packet.height,
                                        'sdk_format': packet.sdk_format, 'profiles': self.state.hello,
                                    }, metadata, indent=2)
                                self.recorded_frames += 1
                            with self.condition:
                                if self.pending is not None:
                                    self.state.dropped_depth += 1
                                self.pending = (packet, generation)
                                self.condition.notify()
                        else:
                            raise ValueError('Unexpected repeated camera identity')
            except Exception as exc:
                if not self.stop.is_set():
                    logger.warning('Live camera input ended: %s', exc)
                    self.state.disconnected(str(exc))
            else:
                if not self.stop.is_set():
                    self.state.disconnected('Capture helper disconnected')
            finally:
                self.client = None
                with self.condition:
                    self.pending = None

    def _convert(self):
        failures = consecutive = successes = 0
        options = {'mode': self.state.mode.name, 'cancel_event': self.stop,
                   'native_profile_dir': self.native_profile_dir}

        def close_converter():
            converter, self.converter = self.converter, None
            if converter is not None:
                try:
                    converter.close()
                except Exception as exc:
                    logger.warning('Depth converter cleanup failed: %s', exc)

        try:
            while not self.stop.is_set():
                packet = None
                try:
                    if self.converter is None:
                        self.converter = create_converter(self.conversion_backend, self.nvram, self.state.serial,
                                                          self.sdk, self.work / 'converter', **options)
                        self.converter.start()
                        provenance = deepcopy(getattr(self.converter, 'provenance', {}))
                        if not isinstance(provenance, dict):
                            raise ValueError('Depth converter provenance must be a mapping')
                        if (self.conversion_backend == 'native'
                                and provenance.get('native_macos_depth_engine') is not True):
                            raise ValueError('Native depth converter did not confirm native macOS execution')
                        if self.conversion_backend == 'native':
                            profile_hash = provenance.get('native_profile_sha256')
                            if (not isinstance(profile_hash, str) or len(profile_hash) != 64
                                    or any(char not in '0123456789abcdefABCDEF' for char in profile_hash)):
                                raise ValueError('Native depth converter did not identify its profile with a SHA-256 hash')
                        with self.state.lock:
                            self.state.converter_provenance = provenance
                            self.state.converter_ready = True
                    with self.condition:
                        self.condition.wait_for(lambda: self.pending is not None or self.stop.is_set(), timeout=.5)
                        if self.stop.is_set():
                            break
                        item, self.pending = self.pending, None
                    if item is None:
                        continue
                    packet, generation = item
                    try:
                        converted = self.converter.convert(packet.payload, packet.sequence)
                    except FrameRejectedError as exc:
                        with self.state.lock:
                            self.state.rejected_depth += 1
                            self.state.last_rejected_reason = str(exc)
                        logger.warning('Discarding malformed depth acquisition %s: %s', packet.sequence, exc)
                        continue
                    with self.state.lock:
                        if self.state.connected and self.state.generation == generation:
                            depth = converted['depth_mm'].copy()
                            depth[~converted['valid']] = 0
                            self.state.accept_depth(packet, depth, converted['process_ms'], converted.get('amplitude'),
                                                    provenance=self.state.converter_provenance)
                            self.state.converter_error = None
                            self.state.conversion_timings = converted.get('timings_ms', {})
                            self.state.transport_encoding = converted.get('encoding', 'raw')
                    successes += 1
                    if successes >= 30:
                        consecutive = 0
                except Exception as exc:
                    if self.stop.is_set():
                        break
                    failures += 1
                    consecutive += 1
                    successes = 0
                    with self.state.lock:
                        self.state.converter_error = str(exc)
                        self.state.converter_ready = False
                        self.state.converter_restarts = failures
                        metadata = {'sequence': packet.sequence if packet else None, 'error': str(exc),
                                    'profiles': self.state.hello, 'failure_count': failures}
                        color = self.state.colors[-1][1] if self.state.colors else None
                    # Bounded ring of real acquisition failures, retained privately.
                    if packet is not None:
                        try:
                            self.work.mkdir(parents=True, exist_ok=True)
                            stem = self.work / ('conversion_failure_%d' % ((failures - 1) % 3 + 1))
                            stem.with_suffix('.bin').write_bytes(packet.payload)
                            stem.with_suffix('.json').write_text(json.dumps(metadata, indent=2))
                            if color:
                                stem.with_suffix('.jpg').write_bytes(color)
                            else:
                                stem.with_suffix('.jpg').unlink(missing_ok=True)
                        except OSError as evidence_error:
                            logger.warning('Could not retain depth failure diagnostics: %s', evidence_error)
                    close_converter()
                    delay = min(30, 2 ** min(consecutive - 1, 5))
                    logger.warning('Depth converter recovery %s in %s seconds: %s', failures, delay, exc)
                    if self.stop.wait(delay):
                        break
        finally:
            close_converter()


class CaptureControl(BaseModel):
    action: Literal['start', 'stop', 'set_mode']
    depth_mode: Literal['nfov', 'wfov-binned'] | None = None


def create_app(preview: LivePreview, calibration=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        preview.start()
        try:
            yield
        finally:
            await asyncio.to_thread(preview.close)

    app = FastAPI(lifespan=lifespan)

    @app.get('/', response_class=HTMLResponse)
    def index():
        return Path(__file__).with_suffix('.html').read_text()

    @app.get('/status')
    def status():
        return preview.state.snapshot(include_images=False)

    @app.post('/control')
    async def control(request: CaptureControl):
        if not hasattr(preview, 'control'):
            raise HTTPException(409, 'This preview was started without managed capture')
        if request.action == 'set_mode' and request.depth_mode is None:
            raise HTTPException(422, 'Select a depth mode')
        try:
            return await asyncio.to_thread(preview.control, request.action, request.depth_mode)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get('/calibration')
    def calibration_status(run_id: str | None = None):
        if calibration is None:
            return {'status': 'unavailable', 'summary': 'No deck profile configured for this preview.'}
        try:
            return calibration.status(run_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post('/calibration')
    def calibrate():
        if calibration is None:
            raise HTTPException(409, 'No deck profile configured')
        try:
            return calibration.start()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get('/calibration/image')
    def calibration_image(run_id: str):
        if calibration is None:
            raise HTTPException(404, 'No deck profile configured')
        try:
            return Response(calibration.review_image(run_id), media_type='image/png',
                            headers={'Cache-Control': 'no-store'})
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get('/point')
    def point(x: int, y: int, sequence: int, stream_id: str | None = None):
        try:
            return preview.state.point(x, y, sequence, stream_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get('/snapshot.npz')
    def numeric_snapshot():
        try:
            arrays = preview.state.numeric_snapshot()
        except ValueError as exc:
            raise HTTPException(503, str(exc)) from exc
        output = io.BytesIO()
        np.savez(output, **arrays)
        return Response(output.getvalue(), media_type='application/octet-stream',
                        headers={'Cache-Control': 'no-store'})

    @app.get('/registered.jpg')
    def registered_rgb():
        try:
            return Response(preview.state.registered_image(), media_type='image/jpeg',
                            headers={'Cache-Control': 'no-store'})
        except ValueError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.websocket('/frames')
    async def frames(ws: WebSocket, max_mm: int = 800):
        await ws.accept()
        if max_mm not in (800, 2000, 6000):
            await ws.close(code=1008)
            return
        try:
            while True:
                data = await asyncio.to_thread(preview.state.snapshot, max_mm)
                await ws.send_json(data)
                await asyncio.sleep(1 / 15)
        except (WebSocketDisconnect, RuntimeError):
            return

    return app


def relay(socket_path: Path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(str(socket_path))
        while True:
            data = sys.stdin.buffer.read1(256 * 1024)
            if not data:
                break
            connection.sendall(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    send = sub.add_parser('relay')
    send.add_argument('--socket', type=Path, required=True)
    serve = sub.add_parser('serve')
    serve.add_argument('--serial', required=True)
    serve.add_argument('--nvram', type=Path, required=True)
    serve.add_argument('--sdk', type=Path, default=Path('.venv/src/orbbec-sdk-v2'))
    serve.add_argument('--work', type=Path, required=True)
    serve.add_argument('--socket', type=Path, required=True)
    serve.add_argument('--port', type=int, default=8127)
    serve.add_argument('--depth-mode', choices=SUPPORTED_MODES, default='nfov')
    serve.add_argument('--conversion-backend', choices=CONVERSION_BACKENDS, default='docker',
                       help='Explicit depth implementation; native never falls back to Docker')
    serve.add_argument('--native-profile-dir', type=Path,
                       help='Private unit-specific native converter profile (native backend only)')
    serve.add_argument('--record-frames', type=int, default=0,
                       help='Retain at most 32 original raw frames locally for verification')
    serve.add_argument('--managed-capture', action='store_true',
                       help='Manage the already-authorized native helper automatically')
    serve.add_argument('--profile', type=Path, help='Profile with explicit deck XYZ teachpoints')
    args = parser.parse_args()
    if args.command == 'relay':
        relay(args.socket)
    else:
        try:
            validate_backend(args.conversion_backend, args.native_profile_dir)
        except ValueError as exc:
            parser.error(str(exc))
        configure_logging()
        conversion_options = {'conversion_backend': args.conversion_backend,
                              'native_profile_dir': args.native_profile_dir.resolve() if args.native_profile_dir else None}
        if args.managed_capture:
            from experimental.femto_macos.live_runtime import ManagedPreview
            preview = ManagedPreview(args.serial, args.nvram.resolve(), args.sdk.resolve(), args.work.resolve(),
                                     args.socket.resolve(), mode=args.depth_mode, **conversion_options)
        else:
            preview = LivePreview(args.serial, args.nvram.resolve(), args.sdk.resolve(), args.work.resolve(), args.socket.resolve(),
                                  mode=args.depth_mode, record_frames=args.record_frames, **conversion_options)
        calibration = None
        if args.profile:
            from experimental.femto_macos.live_calibration import DeckCalibration
            calibration = DeckCalibration(preview, args.profile.resolve(), args.work.resolve() / 'calibration-runs')
        uvicorn.run(create_app(preview, calibration), host='127.0.0.1', port=args.port, access_log=False)


if __name__ == '__main__':
    main()
