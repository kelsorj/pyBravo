"""Read-only factory RGB calibration and geometric registration for Femto Bolt.

Uses the documented SDK vendor read protocol directly, without detaching a
kernel driver. Capture must be stopped first. Calibration is private to the
device serial and is never replaced by a fit to the deck being measured.
"""
from __future__ import annotations

import ctypes as C
import ctypes.util
import hashlib
import json
import struct
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np


def _usb_library(path: str | None = None):
    library = C.CDLL(path or ctypes.util.find_library('usb-1.0') or '/opt/homebrew/lib/libusb-1.0.dylib')
    signatures = {
        'libusb_init': ([C.POINTER(C.c_void_p)], C.c_int),
        'libusb_open_device_with_vid_pid': ([C.c_void_p, C.c_uint16, C.c_uint16], C.c_void_p),
        'libusb_get_device': ([C.c_void_p], C.c_void_p),
        'libusb_get_device_descriptor': ([C.c_void_p, C.c_void_p], C.c_int),
        'libusb_get_string_descriptor_ascii': ([C.c_void_p, C.c_uint8, C.c_void_p, C.c_int], C.c_int),
        'libusb_control_transfer': ([C.c_void_p, C.c_uint8, C.c_uint8, C.c_uint16,
                                    C.c_uint16, C.c_void_p, C.c_uint16, C.c_uint], C.c_int),
        'libusb_close': ([C.c_void_p], None), 'libusb_exit': ([C.c_void_p], None),
    }
    for name, (args, result) in signatures.items():
        method = getattr(library, name)
        method.argtypes, method.restype = args, result
    return library


def read_device_calibration(serial: str, directory: str | Path) -> dict:
    """Read only properties 4027/4029 from a stopped camera as the current user."""
    lib = _usb_library()
    context = C.c_void_p()
    if lib.libusb_init(C.byref(context)) != 0:
        raise RuntimeError('Cannot initialize USB calibration reader')
    handle = None
    try:
        handle = lib.libusb_open_device_with_vid_pid(context, 0x2BC5, 0x066B)
        if not handle:
            raise RuntimeError('Stop capture before reading factory RGB calibration')
        descriptor = C.create_string_buffer(18)
        if lib.libusb_get_device_descriptor(lib.libusb_get_device(handle), descriptor) != 0:
            raise RuntimeError('Cannot identify calibration camera')
        value = C.create_string_buffer(256)
        count = lib.libusb_get_string_descriptor_ascii(handle, descriptor.raw[16], value, 256)
        if count <= 0 or value.raw[:count].decode() != serial:
            raise ValueError('Factory calibration camera serial mismatch')
        request_id = 100

        def request(opcode: int, payload: bytes, receive: int = 1024) -> bytes:
            nonlocal request_id
            request_id += 1
            packet = struct.pack('<4H', 0x4D47, len(payload) // 2, opcode, request_id) + payload
            buffer = C.create_string_buffer(packet.ljust(64, b'\0'))
            sent = lib.libusb_control_transfer(handle, 0x21, 1, 2 << 8, (4 << 8) | 2, buffer, 64, 1500)
            if sent != 64:
                raise RuntimeError('Factory calibration read request failed: %s' % sent)
            buffer = C.create_string_buffer(receive)
            count = lib.libusb_control_transfer(handle, 0xA1, 0x81, (2 if receive == 64 else 3) << 8,
                                               (4 << 8) | 2, buffer, receive, 1500)
            if count < 10:
                raise RuntimeError('Factory calibration response failed: %s' % count)
            magic, words, returned_opcode, returned_id, error = struct.unpack('<5H', buffer.raw[:10])
            if (magic, returned_opcode, returned_id, error) != (0x4252, opcode, request_id, 0):
                raise ValueError('Factory calibration response identity or status mismatch')
            end = 8 + 2 * words
            if not 10 <= end <= count:
                raise ValueError('Truncated factory calibration response')
            return buffer.raw[10:end]

        blobs = {}
        for property_id in (4027, 4029):
            header = request(17, struct.pack('<I', property_id), 64)
            if len(header) != 4:
                raise ValueError('Malformed factory calibration size')
            size = struct.unpack('<I', header)[0]
            try:
                if not 0 < size <= 1024 * 1024:
                    raise ValueError('Factory calibration exceeds the size bound')
                pieces = []
                for offset in range(0, size, 768):
                    length = min(768, size - offset)
                    piece = request(18, struct.pack('<III', property_id, offset, length))
                    if len(piece) < length:
                        raise ValueError('Truncated factory calibration chunk')
                    pieces.append(piece[:length])
                blobs[property_id] = b''.join(pieces)
            finally:
                request(19, struct.pack('<I', property_id), 64)
        description = json.loads(blobs[4029])
        if description['CalibrationInformation']['Metadata']['SerialId'] != serial:
            raise ValueError('Stored factory calibration identity mismatch')
        if len(blobs[4027]) % 176 or not blobs[4027]:
            raise ValueError('Unsupported factory alignment record size')
        output = Path(directory)
        output.mkdir(parents=True, exist_ok=True)
        manifest = {'schema_version': 1, 'serial': serial,
                    'source': 'device factory properties 4027 and 4029; read only', 'files': {}}
        for property_id, data in blobs.items():
            name = '%s.bin' % property_id
            temporary = output / (name + '.tmp')
            temporary.write_bytes(data)
            temporary.replace(output / name)
            manifest['files'][name] = hashlib.sha256(data).hexdigest()
        temporary = output / 'manifest.json.tmp'
        temporary.write_text(json.dumps(manifest, indent=2))
        temporary.replace(output / 'manifest.json')
        return manifest
    finally:
        if handle:
            lib.libusb_close(handle)
        lib.libusb_exit(context)


@dataclass(frozen=True)
class FactoryAlignment:
    serial: str
    source_sha256: str
    width: int
    height: int
    camera_matrix: np.ndarray
    distortion: np.ndarray
    rotation: np.ndarray
    translation_mm: np.ndarray

    def project(self, camera_xyz_mm: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        xyz = np.asarray(camera_xyz_mm, float)
        colored = xyz @ self.rotation.T + self.translation_mm
        pixels = cv2.projectPoints(colored.reshape(-1, 3), np.zeros(3), np.zeros(3),
                                   self.camera_matrix, self.distortion)[0].reshape(*xyz.shape[:-1], 2)
        valid = (np.isfinite(xyz).all(axis=-1) & np.isfinite(pixels).all(axis=-1) & (colored[..., 2] > 0)
                 & (pixels[..., 0] >= 0) & (pixels[..., 0] < self.width - 1)
                 & (pixels[..., 1] >= 0) & (pixels[..., 1] < self.height - 1))
        return pixels, valid

    def register(self, depth_mm: np.ndarray, color_bgr: np.ndarray, rays: np.ndarray) -> dict:
        if color_bgr.shape != (self.height, self.width, 3) or rays.shape != (*depth_mm.shape, 3):
            raise ValueError('Registration arrays disagree with factory image geometry')
        xyz = rays * depth_mm[..., None]
        pixels, valid = self.project(xyz)
        valid &= depth_mm > 0
        # Splat each observed sample to the nearest color pixel. No synthetic
        # depth is inserted between surfaces or across unobserved pixels.
        colored_z = (xyz @ self.rotation.T + self.translation_mm)[..., 2]
        xy = np.rint(pixels[valid]).astype(int)
        indices = xy[:, 1] * self.width + xy[:, 0]
        zbuffer = np.full(self.width * self.height, np.inf)
        np.minimum.at(zbuffer, indices, colored_z[valid])
        nearest = zbuffer[indices]
        visible = colored_z[valid] <= nearest + .5 + .002 * nearest
        color_valid = valid.copy()
        color_valid[valid] = visible
        mapping = np.where(color_valid[..., None], pixels, -1).astype(np.float32)
        color_on_depth = cv2.remap(color_bgr, mapping, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
        color_on_depth[~color_valid] = 0
        aligned = np.where(np.isfinite(zbuffer), np.clip(zbuffer, 0, 65535), 0).reshape(self.height, self.width)
        return {'color_in_depth_bgr': color_on_depth, 'color_in_depth_valid': color_valid,
                'depth_in_color_mm': np.rint(aligned).astype(np.uint16)}

    def provenance(self) -> dict:
        return {'serial': self.serial, 'factory_alignment_sha256': self.source_sha256,
                'color_size': [self.width, self.height], 'method': 'device factory 3D projection',
                'rotation_determinant': float(np.linalg.det(self.rotation)),
                'rotation_orthogonality_error': float(np.linalg.norm(self.rotation.T @ self.rotation - np.eye(3))),
                'factory_transform_used_unchanged': True,
                'rgb_intrinsics_scaling': 'Orbbec SDK direct fx, fy, cx, cy scaling; no half-pixel offset',
                'aligned_depth_holes': 'unobserved color pixels remain zero; no hole filling'}


def load_alignment(directory: str | Path, serial: str, color_size=(1280, 720)) -> FactoryAlignment:
    directory = Path(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    if manifest.get('serial') != serial or manifest.get('schema_version') != 1:
        raise ValueError('Factory RGB calibration identity mismatch')
    blobs = {}
    for name in ('4027.bin', '4029.bin'):
        path = directory / name
        if path.stat().st_size > 1024 * 1024:
            raise ValueError('Factory calibration file is too large')
        blobs[name] = path.read_bytes()
        if hashlib.sha256(blobs[name]).hexdigest() != manifest['files'].get(name):
            raise ValueError('Factory RGB calibration hash mismatch')
    metadata = json.loads(blobs['4029.bin'])['CalibrationInformation']['Metadata']
    if metadata['SerialId'] != serial:
        raise ValueError('Factory RGB calibration payload serial mismatch')
    width, height = color_size
    if min(width, height) <= 0 or max(width, height) > 4096:
        raise ValueError('Unsupported RGB image size')
    payload = blobs['4027.bin']
    if not payload or len(payload) % 176:
        raise ValueError('Malformed factory alignment record table')
    for offset in range(0, len(payload), 176):
        fx, fy, cx, cy, w, h = struct.unpack_from('<4f2h', payload, offset + 20)
        if min(w, h) <= 0 or abs(width / w - height / h) > 1e-6:
            continue
        scale = width / w
        # Match Orbbec SDK v2 src/device/component/param/AlgParamManager.cpp:229-233:
        # all four intrinsic coordinates scale directly, without a pixel-center offset.
        matrix = np.array([[fx * scale, 0, cx * scale],
                           [0, fy * scale, cy * scale], [0, 0, 1.]])
        distortion = np.array(struct.unpack_from('<8f', payload, offset + 72))[[0, 1, 6, 7, 2, 3, 4, 5]]
        transform = np.array(struct.unpack_from('<12f', payload, offset + 104))
        rotation, translation = transform[:9].reshape(3, 3), transform[9:]
        if (not all(np.isfinite(a).all() for a in (matrix, distortion, transform)) or min(fx, fy) <= 0
                or np.linalg.norm(rotation.T @ rotation - np.eye(3)) > .05
                or not .95 < np.linalg.det(rotation) < 1.05 or np.linalg.norm(translation) > 200):
            raise ValueError('Factory alignment parameters outside physical bounds')
        return FactoryAlignment(serial, manifest['files']['4027.bin'], width, height,
                                matrix, distortion, rotation, translation)
    raise ValueError('Factory alignment has no matching RGB aspect ratio')


def validate_registration(snapshots: list[dict], deck_report: dict, alignment: FactoryAlignment) -> dict:
    """Check unchanged factory registration against independently seen RGB corners."""
    from pybravo.vision.card_reader import read_markers
    tracks = {}
    for snapshot in snapshots:
        encoded = snapshot.get('rgb_jpeg')
        if encoded is None:
            continue
        rgb = cv2.imdecode(np.asarray(encoded, np.uint8), cv2.IMREAD_COLOR)
        if rgb is None or rgb.shape[:2] != (alignment.height, alignment.width):
            continue
        for marker in read_markers(rgb)['markers']:
            if str(marker['role']).startswith('standing'):
                continue
            tracks.setdefault(marker['id'], []).append(marker['corners'])
    markers = {key: np.median(corners, axis=0) for key, corners in tracks.items()
               if len(corners) >= max(3, len(snapshots) // 2)}
    observations = []
    for point in deck_report.get('marker_correspondences', []):
        marker_id = point['marker_id']
        xyz = point.get('measured_camera_mm')
        if xyz is None or marker_id not in markers:
            continue
        projected, valid = alignment.project(np.array([xyz]))
        if not valid[0]:
            continue
        observed = markers[marker_id][point['corner_index']]
        observations.append({'marker_id': marker_id, 'position': point['position'],
                             'corner_index': point['corner_index'],
                             'projected_rgb_px': projected[0].tolist(), 'observed_rgb_px': observed.tolist(),
                             'error_px': float(np.linalg.norm(projected[0] - observed))})
    errors = np.array([point['error_px'] for point in observations])
    rms = float(np.sqrt(np.mean(errors ** 2))) if len(errors) else None
    positions = sorted({point['position'] for point in observations})
    passed = len(errors) >= 12 and len(positions) >= 3 and rms <= 3.0
    return {**alignment.provenance(), 'status': 'validated' if passed else 'review_required',
            'rms_error_px': rms, 'maximum_error_px': float(errors.max()) if len(errors) else None,
            'corners_checked': len(errors), 'positions_checked': positions, 'observations': observations,
            'parameters_fitted_to_test_data': False,
            'threshold_rms_px': 3.0,
            'note': 'Native depth remains authoritative; registration preview uses unchanged factory parameters.'}
