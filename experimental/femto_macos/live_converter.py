"""Persistent, local-only conversion of explicit live Bolt transport modes.

The parent acquisition process owns USB and identity selection. This adapter
requires matching saved factory calibration, and retains one engine context
inside a network-isolated local Linux container. It never opens the camera.
"""

from __future__ import annotations

import logging
import math
import struct
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote

import numpy as np

from experimental.femto_macos.conversion_backend import FrameRejectedError
from experimental.femto_macos.conversion_input import (
    _frame_parts,
    load_unit_calibration,
)
from experimental.femto_macos.conversion_input import (
    _source_mask as _source_mask,
)
from experimental.femto_macos.conversion_input import (
    prepare_live_frame as prepare_live_frame,
)
from experimental.femto_macos.depth_modes import get_mode
from experimental.femto_macos.docker_transport import (
    DockerStream,
    DockerUnixClient,
    OperationCancelled,
    local_docker_environment,
    remaining,
)
from experimental.femto_macos.offline_depth import DEFAULT_IMAGE
from experimental.femto_macos.runtime_cache import create_container, default_cache_dir, ensure_runtime, remove_container

logger = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
REQUEST = struct.Struct("<4sIIQffI")
RESPONSE = struct.Struct("<4sIQIIIf")
READY = struct.Struct("<4sIIIIIIIII")
ACK = struct.Struct("<4sIQI")
# Retain the NFOV constants for callers of the original experimental API.
_DEFAULT_MODE = get_mode("nfov")
WIDTH, HEIGHT = _DEFAULT_MODE.width, _DEFAULT_MODE.height
RAW_BYTES, OUTPUT_BYTES = _DEFAULT_MODE.raw_bytes, _DEFAULT_MODE.output_bytes


class LiveDepthConverter:
    """One bounded, acknowledged frame exchange over the local Docker socket.

    The runtime binary is cached by its complete inputs. Calibration is uploaded
    only into this instance's isolated container and is never placed in the cache.
    """

    def __init__(self, nvram_dir: str | Path, serial: str, sdk_dir: str | Path,
                 work_dir: str | Path, *, image: str = DEFAULT_IMAGE,
                 frame_timeout_s: float = 5.0, mode: str = "nfov",
                 startup_timeout_s: float = 45.0, cancel_event: threading.Event | None = None,
                 cache_dir: str | Path | None = None, compression: str = "auto",
                 worker_threads: int = 8) -> None:
        if not math.isfinite(frame_timeout_s) or not 0 < frame_timeout_s <= 60:
            raise ValueError("Frame timeout must be positive and at most 60 seconds")
        if not math.isfinite(startup_timeout_s) or not 0 < startup_timeout_s <= 120:
            raise ValueError("Startup timeout must be positive and at most 120 seconds")
        if compression not in {"auto", "none"}:
            raise ValueError("Compression must be auto or none")
        if type(worker_threads) is not int or not 1 <= worker_threads <= 8:
            raise ValueError("Depth worker threads must be an integer from 1 to 8")
        self.nvram_dir, self.serial = Path(nvram_dir), serial
        self.sdk_dir, self.work_dir = Path(sdk_dir), Path(work_dir)
        self.image, self.frame_timeout_s = image, frame_timeout_s
        self.startup_timeout_s, self.compression = startup_timeout_s, compression
        self.worker_threads = worker_threads
        self.mode = get_mode(mode)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir()
        self.provenance: dict = {}
        self._container: str | None = None
        self._client: DockerUnixClient | None = None
        self._stream: DockerStream | None = None
        self._stderr: deque[bytes] = deque(maxlen=16)
        self._lock, self._state_lock = threading.Lock(), threading.Lock()
        self._closed = threading.Event()
        self._events = (self._closed,) + ((cancel_event,) if cancel_event is not None else ())
        self._starting = False
        self._lz4 = None
        self._shuffle = None
        self._phase = "not started"

    def start(self) -> None:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("Live depth converter has an active operation")
        try:
            with self._state_lock:
                if self._starting or self._stream is not None or self._container is not None:
                    raise RuntimeError("Live depth converter is already started")
                self._starting = True
                self._closed.clear()
        except Exception:
            self._lock.release()
            raise
        started = time.monotonic()
        deadline = started + self.startup_timeout_s
        self.provenance, self._stderr = {}, deque(maxlen=16)
        try:
            remaining(deadline, self._events)
            calibration, evidence = load_unit_calibration(self.nvram_dir, self.serial)
            environment = local_docker_environment(deadline, self._events)
            self._client = client = DockerUnixClient(environment["DOCKER_HOST"], self._events)
            host = client.json("GET", "/info", deadline)
            if host.get("OSType") != "linux" or host.get("Architecture") not in {"arm64", "aarch64"}:
                raise ValueError("The live helper needs a local Linux ARM64 Docker engine")
            image = client.json("GET", "/images/" + quote(self.image, safe="") + "/json", deadline)
            self._phase = "preparing cached runtime"
            bundle = ensure_runtime(client, image["Id"], self.sdk_dir, self.cache_dir, deadline)
            self._container = create_container(client, bundle.image_id, deadline, purpose="live",
                                               worker_threads=self.worker_threads)
            self._phase = "uploading calibration"
            client.put_files(self._container, {"stream_depth_engine": (bundle.worker, 0o500),
                                               "libdepthengine.so.2.0": (bundle.engine, 0o400),
                                               "calibration.bin": (calibration, 0o400)}, deadline)
            self._stream = client.exec(self._container, ["/work/stream_depth_engine", "/work/libdepthengine.so.2.0",
                                                         "/work/calibration.bin", self.mode.name], deadline)
            self._stderr = self._stream.stderr
            self._phase = "initializing factory depth engine"
            ready = READY.unpack(self._read_exact(READY.size, deadline))
            if (ready[0] != b"FDY3" or ready[1] != 3 or ready[2] != 2
                    or ready[5:9] != (self.mode.engine_mode, self.mode.width, self.mode.height, self.mode.output_bytes)
                    or ready[9] & ~1):
                raise RuntimeError("Unsupported live depth engine handshake")
            self._lz4 = None
            if self.compression == "auto" and ready[9] & 1:
                try:
                    import lz4.block
                    self._lz4 = lz4.block
                except ImportError:
                    logger.info("Optional LZ4 is unavailable; using lossless raw depth transport")
            self._shuffle = np.empty((2, self.mode.raw_bytes // 2), dtype=np.uint8) if self._lz4 else None
            self.provenance = {
                **evidence, "engine_version": list(ready[2:5]),
                "engine_sha256": bundle.manifest["engine_sha256"], "worker_sha256": bundle.manifest["worker_sha256"],
                "runtime_bundle_sha256": bundle.identity, "runtime_cache_hit": bundle.cache_hit,
                "docker_image_id": bundle.image_id, "docker_endpoint": environment["DOCKER_HOST"],
                "transport": "local-docker-api", "lossless_compression_available": bool(self._lz4),
                "worker_threads": self.worker_threads,
                "depth_mode": self.mode.name, "depth_engine_mode": self.mode.engine_mode,
                "depth_width": self.mode.width, "depth_height": self.mode.height,
                "native_macos_depth_engine": False, "factory_calibration_used": True,
                "startup_ms": (time.monotonic() - started) * 1000,
            }
            remaining(deadline, self._events)
            self._phase = "ready"
            logger.info("Live depth engine %s ready for camera %s, mode %s, cached=%s",
                        self.provenance["engine_version"], self.serial, self.mode.name, bundle.cache_hit)
        except Exception:
            self.close()
            raise
        finally:
            with self._state_lock:
                self._starting = False
            self._lock.release()

    def _diagnostic_message(self, message: str) -> str:
        tail = b"".join(self._stderr).decode("utf-8", errors="replace")[-2000:]
        return f"{message} ({self._phase})" + (": " + tail if tail else "")

    def _read_exact(self, size: int, deadline: float) -> bytes:
        stream = self._stream
        if stream is None:
            raise RuntimeError("Live depth converter is not running")
        return stream.read(size, deadline)

    def _write(self, data: bytes | memoryview, deadline: float) -> None:
        stream = self._stream
        if stream is None:
            raise RuntimeError("Live depth converter is not running")
        stream.send(data, deadline)

    def _ack(self, stage: int, sequence: int, encoded_bytes: int, deadline: float) -> None:
        response = ACK.unpack(self._read_exact(ACK.size, deadline))
        if response != (b"FDA1", stage, sequence, encoded_bytes):
            raise RuntimeError("Invalid depth input acknowledgment")

    def _encode(self, parts: tuple[memoryview, ...]) -> tuple[int, tuple[bytes | memoryview, ...]]:
        if self._lz4 is None:
            return 0, parts
        offset = 0
        for part in parts:
            pairs = np.frombuffer(part, dtype=np.uint8).reshape(-1, 2)
            end = offset + len(pairs)
            self._shuffle[0, offset:end] = pairs[:, 0]
            self._shuffle[1, offset:end] = pairs[:, 1]
            offset = end
        compressed = self._lz4.compress(self._shuffle, mode="fast", acceleration=4, store_size=False)
        if len(compressed) >= self.mode.raw_bytes * .85:
            return 0, parts
        return 1, (compressed,)

    def convert(self, raw_transport_payload: bytes, sequence: int) -> dict:
        if type(sequence) is not int or not 0 <= sequence < 2**64:
            raise ValueError("Sequence must be an unsigned 64-bit integer")
        with self._lock:
            if self._stream is None or self._closed.is_set():
                raise RuntimeError("Live depth converter is not running")
            started = time.monotonic()
            self._phase = f"frame {sequence} validation"
            try:
                parts, sensor, laser, source_mask = _frame_parts(raw_transport_payload, self.mode)
            except ValueError as exc:
                raise FrameRejectedError(str(exc)) from exc
            prepared_at = time.monotonic()
            encoding, encoded = self._encode(parts)
            encoded_at = time.monotonic()
            size = sum(len(part) for part in encoded)
            deadline = started + self.frame_timeout_s
            try:
                self._phase = f"frame {sequence} header acknowledgment"
                self._write(REQUEST.pack(b"FDI2", size, self.mode.raw_bytes, sequence, sensor, laser, encoding), deadline)
                self._ack(1, sequence, size, deadline)
                header_at = time.monotonic()
                self._phase = f"frame {sequence} body acknowledgment ({size} encoded bytes)"
                for part in encoded:
                    self._write(part, deadline)
                self._ack(2, sequence, size, deadline)
                uploaded_at = time.monotonic()
                self._phase = f"frame {sequence} engine response"
                magic, output_size, returned, width, height, code, milliseconds = RESPONSE.unpack(
                    self._read_exact(RESPONSE.size, deadline))
                if (magic != b"FDO1" or returned != sequence or code != 0 or output_size != self.mode.output_bytes
                        or (width, height) != (self.mode.width, self.mode.height)
                        or not math.isfinite(milliseconds) or milliseconds < 0):
                    raise RuntimeError(f"Invalid live depth response (status {code})")
                processed_at = time.monotonic()
                self._phase = f"frame {sequence} output payload"
                planes = np.empty((2, self.mode.height, self.mode.width), dtype="<u2")
                self._stream.read_into(memoryview(planes), deadline)
                received_at = time.monotonic()
                depth, amplitude = planes[0], planes[1]
                valid = (depth > 0) & source_mask
                depth[~valid] = 0
                completed_at = time.monotonic()
                self._phase = "ready"
                return {"depth_mm": depth, "amplitude": amplitude, "valid": valid,
                        "sequence": sequence, "process_ms": float(milliseconds),
                        "sensor_temperature_c": sensor, "laser_temperature_c": laser,
                        "encoding": "lz4-byte-shuffle" if encoding else "raw", "encoded_bytes": size,
                        "timings_ms": {"prepare": (prepared_at - started) * 1000,
                                       "encode": (encoded_at - prepared_at) * 1000,
                                       "header": (header_at - encoded_at) * 1000,
                                       "upload": (uploaded_at - header_at) * 1000,
                                       "engine_wait": (processed_at - uploaded_at) * 1000,
                                       "download": (received_at - processed_at) * 1000,
                                       "output_mask": (completed_at - received_at) * 1000,
                                       "engine": float(milliseconds), "total": (completed_at - started) * 1000}}
            except Exception as exc:
                message = self._diagnostic_message(str(exc))
                self.close()
                if isinstance(exc, TimeoutError):
                    raise TimeoutError(message) from exc
                if isinstance(exc, OperationCancelled):
                    raise OperationCancelled(message) from exc
                raise RuntimeError(message) from exc

    def close(self) -> None:
        self._closed.set()
        with self._state_lock:
            stream, self._stream = self._stream, None
            container, self._container = self._container, None
            client = self._client
        if stream is not None:
            stream.close()
        if container is not None and client is not None:
            remove_container(client, container)

    def __enter__(self) -> LiveDepthConverter:
        self.start()
        return self

    def __exit__(self, *_args) -> None:
        self.close()
