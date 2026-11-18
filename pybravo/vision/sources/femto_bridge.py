"""Read the local Femto conversion bridge without opening USB or moving hardware.

The bridge provides native depth and a separately captured RGB image. Native
samples never populate the aligned ``CameraFrame.depth`` field.
"""

from __future__ import annotations

import io
import ipaddress
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass

import numpy as np

from pybravo.vision.camera import CameraFrame
from pybravo.vision.mjpeg import jpeg_size
from pybravo.vision.sources.base import CameraError, CameraSource

_MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
_MAX_JSON_BYTES = 256 * 1024
_MODE_SHAPES = {"nfov": (576, 640), "wfov-binned": (512, 512)}


def validate_bridge_url(url: str) -> str:
    """Only an explicit local HTTP endpoint may receive capture controls."""
    try:
        parsed = urllib.parse.urlsplit(url)
        local = ipaddress.ip_address(parsed.hostname or "").is_loopback
        port = parsed.port
    except (ValueError, TypeError) as exc:
        raise ValueError("Femto bridge URL must use a literal loopback address") from exc
    if (parsed.scheme != "http" or not local or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or port is not None and not 1 <= port <= 65535):
        raise ValueError("Femto bridge URL must be a local HTTP origin")
    return url.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise CameraError("Femto bridge redirects are not allowed")


class FemtoBridgeClient:
    def __init__(self, url: str, timeout_s: float = 2.0):
        self.url = validate_bridge_url(url)
        self.timeout_s = timeout_s
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request(self, path: str, *, payload: dict | None = None) -> bytes:
        parsed = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(parsed.query, strict_parsing=True)
        valid_query = not query
        if parsed.path in ('/calibration', '/calibration/image') and set(query) == {'run_id'}:
            valid_query = len(query['run_id']) == 1 and bool(re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', query['run_id'][0]))
        if parsed.path == '/point':
            valid_query = (set(query) in ({'x', 'y', 'sequence'}, {'x', 'y', 'sequence', 'stream_id'})
                           and all(len(query[k]) == 1 and re.fullmatch(r'[0-9]{1,20}', query[k][0])
                                   for k in ('x', 'y', 'sequence'))
                           and ('stream_id' not in query or len(query['stream_id']) == 1
                                and re.fullmatch(r'[a-f0-9]{32}', query['stream_id'][0])))
        if (parsed.path not in ('/snapshot.npz', '/status', '/control', '/calibration', '/calibration/image', '/point', '/registered.jpg')
                or parsed.scheme or parsed.netloc or parsed.fragment or not valid_query
                or payload is not None and parsed.path not in ('/control', '/calibration')):
            raise CameraError("Unsupported Femto bridge operation")
        data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
        request = urllib.request.Request(self.url + path, data=data,
                                         headers={"Content-Type": "application/json"} if data else {})
        limit = _MAX_SNAPSHOT_BYTES if parsed.path in ('/snapshot.npz', '/registered.jpg', '/calibration/image') else _MAX_JSON_BYTES
        try:
            timeout = max(45.0, self.timeout_s) if parsed.path == '/control' else self.timeout_s
            with self.opener.open(request, timeout=timeout) as response:
                body = response.read(limit + 1)
            if len(body) > limit:
                raise CameraError("Femto bridge response exceeds its size limit")
            return body
        except (urllib.error.URLError, OSError) as exc:
            raise CameraError("Femto bridge is unavailable: %s" % exc) from exc

    def json(self, path: str, *, payload: dict | None = None) -> dict:
        try:
            result = json.loads(self.request(path, payload=payload))
        except (ValueError, UnicodeError) as exc:
            raise CameraError("Femto bridge returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise CameraError("Femto bridge returned invalid status")
        return result


@dataclass(frozen=True)
class BridgeSnapshot:
    frame: CameraFrame
    rgb_jpeg: bytes
    metadata: dict


def _read_array(archive: zipfile.ZipFile, name: str, *, depth: bool = False) -> np.ndarray:
    """Check the declared array allocation before NumPy reads its data."""
    with archive.open(name + ".npy") as stream:
        version = np.lib.format.read_magic(stream)
        if version == (1, 0):
            shape, _, dtype = np.lib.format.read_array_header_1_0(stream)
        elif version == (2, 0):
            shape, _, dtype = np.lib.format.read_array_header_2_0(stream)
        else:
            raise ValueError("Unsupported snapshot array format")
        if dtype.hasobject or dtype.fields is not None:
            raise ValueError("Snapshot arrays must contain plain numeric values")
        if depth:
            if shape not in _MODE_SHAPES.values() or dtype != np.dtype("uint16"):
                raise ValueError("Unsupported native depth array")
        elif len(shape) != 1 or dtype != np.dtype("uint8") or not 0 < shape[0] <= (
                _MAX_JSON_BYTES if name == "metadata_json" else 4 * 1024 * 1024):
            raise ValueError("Unsupported snapshot byte array")
    return np.load(io.BytesIO(archive.read(name + ".npy")), allow_pickle=False)


def decode_snapshot(data: bytes, serial: str, *, max_frame_age_s: float = 3.0,
                    now: float | None = None) -> BridgeSnapshot:
    """Validate identity, units and original capture times before publishing."""
    try:
        if not data or len(data) > _MAX_SNAPSHOT_BYTES:
            raise ValueError("Snapshot exceeds its size bound")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            expected = {"depth_mm.npy", "rgb_jpeg.npy", "metadata_json.npy"}
            names = {entry.filename for entry in entries}
            if (len(entries) != len(names) or not expected <= names
                    or not names <= expected | {"amplitude.npy"}
                    or sum(entry.file_size for entry in entries) > _MAX_SNAPSHOT_BYTES):
                raise ValueError("Unexpected snapshot members or expanded size")
            metadata = json.loads(_read_array(archive, "metadata_json").tobytes())
            depth = _read_array(archive, "depth_mm", depth=True)
            jpeg = _read_array(archive, "rgb_jpeg").tobytes()
        if (not isinstance(metadata, dict) or type(metadata.get("schema_version")) is not int
                or metadata["schema_version"] != 1):
            raise ValueError("Unsupported snapshot schema")
        if (metadata.get("live") is not True or metadata.get("connected") is not True
                or type(metadata.get("generation")) is not int or metadata["generation"] < 0):
            raise ValueError("Snapshot is not from a live capture generation")
        if metadata.get("serial") != serial:
            raise ValueError("Femto bridge camera serial does not match configuration")
        mode = metadata.get("depth_mode")
        if mode not in _MODE_SHAPES or depth.shape != _MODE_SHAPES[mode]:
            raise ValueError("Depth raster does not match its camera mode")
        if metadata.get("depth_units") != "mm" or metadata.get("depth_aligned_to_color") is not False:
            raise ValueError("Snapshot must identify native, unaligned millimetre depth")
        current = time.time() if now is None else now
        for key in ("depth_captured_at", "color_captured_at"):
            stamp = metadata.get(key)
            if (isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp)
                    or not -0.1 <= current - stamp <= max_frame_age_s):
                raise ValueError("Femto bridge returned stale or invalid capture timestamps")
        for key in ("depth_sequence", "color_sequence"):
            if type(metadata.get(key)) is not int or metadata[key] <= 0:
                raise ValueError("Snapshot requires positive frame counters")
        size = jpeg_size(jpeg)
        if size is None or not (0 < size[0] <= 4096 and 0 < size[1] <= 3072 and size[0] * size[1] <= 10_000_000):
            raise ValueError("Invalid RGB JPEG dimensions")
        import cv2

        color = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if color is None or color.shape != (size[1], size[0], 3):
            raise ValueError("Invalid RGB JPEG")
        frame = CameraFrame(color=color, depth=None,
                            timestamp=min(metadata["depth_captured_at"], metadata["color_captured_at"]),
                            native_depth_raw=depth, depth_scale_m=0.001, depth_aligned_to_color=False)
        return BridgeSnapshot(frame, jpeg, metadata)
    except (ValueError, TypeError, KeyError, OSError, EOFError, zipfile.BadZipFile) as exc:
        raise CameraError("Invalid Femto snapshot: %s" % exc) from exc


class FemtoBridgeSource(CameraSource):
    kind = "femto_bridge"

    def __init__(self, camera_id: str, *, serial: str, url: str = "http://127.0.0.1:8127",
                 fps: float = 10, max_frame_age_s: float = 3.0, client=None, **common):
        super().__init__(camera_id, **common)
        if not isinstance(serial, str) or not serial or len(serial) > 128:
            raise ValueError("An explicit Femto camera serial is required")
        if not math.isfinite(fps) or not 0 < fps <= 30:
            raise ValueError("Femto bridge polling rate must be between 0 and 30 FPS")
        if not math.isfinite(max_frame_age_s) or not 0 < max_frame_age_s <= 10:
            raise ValueError("Femto bridge freshness bound must be between 0 and 10 seconds")
        validate_bridge_url(url)
        self.serial = serial
        self._fps = fps
        self._max_frame_age_s = max_frame_age_s
        self._client = client or FemtoBridgeClient(url)
        self._snapshot: BridgeSnapshot | None = None
        self._snapshot_lock = threading.Lock()
        self._epoch = 0

    @property
    def device_info(self) -> dict:
        with self._snapshot_lock:
            mode = self._snapshot.metadata["depth_mode"] if self._snapshot else None
        return {"serial": self.serial, "provider": self.kind, "depth_profile": {"mode": mode},
                "depth_units": "mm", "depth_aligned_to_color": False}

    def _clear(self):
        with self._snapshot_lock:
            self._snapshot = None
            self._epoch += 1

    def _pump(self):
        self._clear()
        previous = None
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                with self._snapshot_lock:
                    epoch = self._epoch
                snapshot = decode_snapshot(self._client.request("/snapshot.npz"), self.serial,
                                           max_frame_age_s=self._max_frame_age_s)
                signature = tuple(snapshot.metadata[key] for key in (
                    "depth_mode", "depth_sequence", "color_sequence", "depth_captured_at", "color_captured_at"))
                if signature != previous:
                    with self._snapshot_lock:
                        if epoch != self._epoch or self._stop.is_set():
                            continue
                        self._snapshot = snapshot
                    self._publish(snapshot.rgb_jpeg, captured_at=snapshot.metadata["color_captured_at"],
                                  camera_seq=snapshot.metadata["color_sequence"])
                    previous = signature
                self._stop.wait(max(0, 1 / self._fps - (time.monotonic() - started)))
        finally:
            self._clear()

    def _interrupt(self):
        self._clear()

    def latest_camera_frame(self):
        with self._snapshot_lock:
            snapshot = self._snapshot
        if snapshot is None or not -0.1 <= time.time() - snapshot.frame.timestamp <= self._max_frame_age_s:
            return None
        return snapshot.frame

    def capture(self):
        frame = self.latest_camera_frame()
        if frame is None:
            raise CameraError("Femto camera has no fresh native depth and RGB pair")
        return frame

    def native_depth_jpeg(self) -> tuple[bytes, float]:
        jpeg, timestamp, _, _ = self.native_depth_packet()
        return jpeg, timestamp

    def native_depth_packet(self) -> tuple[bytes, float, int, str | None]:
        import cv2

        with self._snapshot_lock:
            snapshot = self._snapshot
        if snapshot is None or not -0.1 <= time.time() - snapshot.frame.timestamp <= self._max_frame_age_s:
            raise CameraError('Femto camera has no fresh native depth and RGB pair')
        frame, sequence = snapshot.frame, snapshot.metadata['depth_sequence']
        values = frame.native_depth_raw.astype(np.float32) * (frame.depth_scale_m * 1000.0)
        scaled = np.uint8(np.clip((values - 150.0) / 650.0, 0, 1) * 255)
        image = cv2.applyColorMap(scaled, cv2.COLORMAP_TURBO)
        image[values <= 0] = 0
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise CameraError("Could not encode native depth preview")
        return encoded.tobytes(), frame.timestamp, sequence, snapshot.metadata.get('stream_id')

    def bridge_point(self, x: int, y: int, sequence: int, stream_id: str | None = None) -> dict:
        self.bridge_status()
        query = {'x': x, 'y': y, 'sequence': sequence}
        if stream_id is not None:
            query['stream_id'] = stream_id
        return self._client.json('/point?' + urllib.parse.urlencode(query))

    def registered_rgb_jpeg(self) -> bytes:
        self.bridge_status()
        return self._client.request('/registered.jpg')

    def calibration_review_image(self, run_id: str) -> bytes:
        self.bridge_status()
        return self._client.request('/calibration/image?' + urllib.parse.urlencode({'run_id': run_id}))

    def bridge_status(self):
        result = self._client.json("/status")
        if result.get("serial") != self.serial:
            raise CameraError("Femto bridge camera serial does not match configuration")
        return result

    def bridge_calibration(self, *, run: bool = False, run_id: str | None = None):
        self.bridge_status()
        path = "/calibration"
        if run_id is not None:
            if run or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", run_id):
                raise CameraError("Invalid calibration run identifier")
            path += "?" + urllib.parse.urlencode({"run_id": run_id})
        return self._client.json(path, payload={} if run else None)

    def control(self, var: str, val: str) -> dict:
        if var == "capture" and val in ("start", "stop"):
            payload = {"action": val}
        elif var == "depth_mode" and val in _MODE_SHAPES:
            payload = {"action": "set_mode", "depth_mode": val}
        else:
            raise CameraError("Unsupported Femto camera control")
        self.bridge_status()  # Never control a bridge configured for another camera.
        result = self._client.json("/control", payload=payload)
        self._clear()
        return result

    def _extra_status(self):
        frame = self.latest_camera_frame()
        with self._snapshot_lock:
            metadata = dict(self._snapshot.metadata) if self._snapshot else {}
        return {"provider": self.kind, "device_info": self.device_info,
                "connected": self._connected and frame is not None, "depth": frame is not None,
                "depth_aligned_to_color": False, "native_depth": frame is not None,
                "depth_mode": metadata.get("depth_mode"), "depth_units": "mm",
                "capture_controls": ["start", "stop", "nfov", "wfov-binned"]}
