"""Factory RGB calibration parsing, geometry and read-only USB protocol."""
import ctypes as C
import hashlib
import json
import struct

import cv2
import numpy as np
import pytest

from experimental.femto_macos import factory_alignment as alignment


def record(*, width=1280, height=720, rotation=None, translation=(20., 0., 0.), focal=(800., 810.)):
    data = bytearray(176)
    struct.pack_into('<4f2h', data, 20, *focal, 639.5, 359.5, width, height)
    struct.pack_into('<8f', data, 72, .1, -.02, .003, .004, -.005, .006, .007, -.008)
    rotation = np.eye(3) if rotation is None else rotation
    struct.pack_into('<12f', data, 104, *np.asarray(rotation).ravel(), *translation)
    return bytes(data)


def description(serial='TEST'):
    return json.dumps({'CalibrationInformation': {'Metadata': {'SerialId': serial}}}).encode()


def save_cache(directory, table=None, *, manifest_serial='TEST', payload_serial='TEST'):
    directory.mkdir(exist_ok=True)
    blobs = {'4027.bin': record() if table is None else table, '4029.bin': description(payload_serial)}
    manifest = {'schema_version': 1, 'serial': manifest_serial,
                'files': {name: hashlib.sha256(data).hexdigest() for name, data in blobs.items()}}
    (directory / '4027.bin').write_bytes(blobs['4027.bin'])
    (directory / '4029.bin').write_bytes(blobs['4029.bin'])
    (directory / 'manifest.json').write_text(json.dumps(manifest))
    return manifest


def test_factory_table_preserves_intrinsics_transform_and_distortion_order(tmp_path):
    manifest = save_cache(tmp_path)
    result = alignment.load_alignment(tmp_path, 'TEST')
    np.testing.assert_allclose(result.camera_matrix, [[800, 0, 639.5], [0, 810, 359.5], [0, 0, 1]])
    np.testing.assert_allclose(result.distortion, [.1, -.02, .007, -.008, .003, .004, -.005, .006])
    np.testing.assert_array_equal(result.rotation, np.eye(3))
    np.testing.assert_array_equal(result.translation_mm, [20, 0, 0])
    assert result.source_sha256 == manifest['files']['4027.bin']
    assert result.provenance()['factory_transform_used_unchanged'] is True


@pytest.mark.parametrize('color_size,expected_matrix', [
    ((640, 360), [[400, 0, 319.75], [0, 405, 179.75], [0, 0, 1]]),
    ((2560, 1440), [[1600, 0, 1279], [0, 1620, 719], [0, 0, 1]]),
])
def test_resolution_scaling_matches_sdk_direct_intrinsic_scaling(tmp_path, color_size, expected_matrix):
    save_cache(tmp_path)
    result = alignment.load_alignment(tmp_path, 'TEST', color_size=color_size)
    np.testing.assert_allclose(result.camera_matrix, expected_matrix)
    # This depth-frame point lies on the color optical axis after the fixed translation.
    projected, valid = result.project(np.array([[-20., 0., 500.]]))
    np.testing.assert_allclose(projected[0], [expected_matrix[0][2], expected_matrix[1][2]])
    assert valid[0]
    assert 'no half-pixel offset' in result.provenance()['rgb_intrinsics_scaling']


def test_resolution_scaling_rejects_incompatible_aspect_ratio(tmp_path):
    save_cache(tmp_path)
    with pytest.raises(ValueError, match='aspect ratio'):
        alignment.load_alignment(tmp_path, 'TEST', color_size=(640, 480))


@pytest.mark.parametrize('manifest_serial,payload_serial', [('OTHER', 'TEST'), ('TEST', 'OTHER')])
def test_both_manifest_and_payload_must_match_selected_camera(tmp_path, manifest_serial, payload_serial):
    save_cache(tmp_path, manifest_serial=manifest_serial, payload_serial=payload_serial)
    with pytest.raises(ValueError, match='identity|serial'):
        alignment.load_alignment(tmp_path, 'TEST')


def test_modified_or_oversize_calibration_is_rejected_before_use(tmp_path):
    save_cache(tmp_path)
    (tmp_path / '4027.bin').write_bytes(b'tampered')
    with pytest.raises(ValueError, match='hash'):
        alignment.load_alignment(tmp_path, 'TEST')
    (tmp_path / '4027.bin').write_bytes(b'x' * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match='too large'):
        alignment.load_alignment(tmp_path, 'TEST')


@pytest.mark.parametrize('table', [b'', b'bad size', record(focal=(0, 810)),
                                  record(rotation=np.diag([1, 1, -1])),
                                  record(translation=(201, 0, 0))])
def test_malformed_or_physically_invalid_record_is_refused(tmp_path, table):
    save_cache(tmp_path, table)
    with pytest.raises(ValueError, match='Malformed|physical'):
        alignment.load_alignment(tmp_path, 'TEST')


def test_small_factory_nonorthogonality_is_preserved_instead_of_silently_refitted(tmp_path):
    rotation = np.diag([1, 1, .99342])
    save_cache(tmp_path, record(rotation=rotation))
    result = alignment.load_alignment(tmp_path, 'TEST')
    np.testing.assert_allclose(result.rotation, rotation, atol=3e-8)
    assert result.provenance()['rotation_determinant'] == pytest.approx(.99342)


def test_distorted_projection_uses_full_3d_transform(tmp_path):
    save_cache(tmp_path)
    result = alignment.load_alignment(tmp_path, 'TEST')
    points = np.array([[30., 40., 500.], [-100., 20., 900.]])
    expected = cv2.projectPoints(points + [20, 0, 0], np.zeros(3), np.zeros(3),
                                 result.camera_matrix, result.distortion)[0][:, 0]
    projected, valid = result.project(points)
    assert valid.all()
    np.testing.assert_allclose(projected, expected)
    assert not result.project(np.array([[0, 0, -100]]))[1][0]


def small_alignment():
    return alignment.FactoryAlignment('TEST', 'sha', 8, 8,
                                       np.array([[2., 0, 3], [0, 2., 3], [0, 0, 1]]),
                                       np.zeros(8), np.eye(3), np.zeros(3))


def test_depth_registration_z_buffer_keeps_nearest_observed_surface_and_holes():
    transform = small_alignment()
    rays = np.array([[[0, 0, 1], [0, 0, 1], [.5, 0, 1]]], float)
    depth = np.array([[600, 300, 0]], np.uint16)
    rgb = np.full((8, 8, 3), 127, np.uint8)
    result = transform.register(depth, rgb, rays)
    assert result['depth_in_color_mm'][3, 3] == 300
    assert np.count_nonzero(result['depth_in_color_mm']) == 1
    assert result['color_in_depth_valid'].tolist() == [[False, True, False]]
    assert result['color_in_depth_bgr'][0, 0].tolist() == [0, 0, 0]
    assert result['color_in_depth_bgr'][0, 2].tolist() == [0, 0, 0]
    assert np.all(result['color_in_depth_bgr'][0, 1] == 127)


def test_registered_color_visibility_tolerates_quantization_but_rejects_farther_surface():
    transform = small_alignment()
    rays = np.array([[[0, 0, 1], [0, 0, 1], [0, 0, 1]]], float)
    depth = np.array([[1000, 1002, 1003]], np.uint16)
    result = transform.register(depth, np.full((8, 8, 3), 127, np.uint8), rays)
    assert result['color_in_depth_valid'].tolist() == [[True, True, False]]
    assert result['depth_in_color_mm'][3, 3] == 1000


def test_registration_refuses_incompatible_rasters_and_does_not_fill_zero_depth():
    transform = small_alignment()
    depth = np.zeros((2, 2), np.uint16)
    rays = np.dstack([np.zeros((2, 2)), np.zeros((2, 2)), np.ones((2, 2))])
    with pytest.raises(ValueError, match='geometry'):
        transform.register(depth, np.zeros((8, 7, 3), np.uint8), rays)
    result = transform.register(depth, np.full((8, 8, 3), 255, np.uint8), rays)
    assert not result['depth_in_color_mm'].any()
    assert not result['color_in_depth_valid'].any()
    assert not result['color_in_depth_bgr'].any()


class FakeUSB:
    """Only the control transfers used by factory reads are implemented."""
    def __init__(self, *, serial='TEST', bad_opcode=None, size_override=None):
        self.serial, self.bad_opcode, self.size_override = serial, bad_opcode, size_override
        self.blobs = {4027: record(), 4029: description()}
        self.commands = []
        self.closed = self.exited = 0
        self.last = None

    def libusb_init(self, context):
        return 0

    def libusb_open_device_with_vid_pid(self, context, vendor, product):
        assert (vendor, product) == (0x2BC5, 0x066B)
        return 1

    def libusb_get_device(self, handle):
        return 2

    def libusb_get_device_descriptor(self, device, descriptor):
        C.memmove(descriptor, b'\0' * 16 + b'\x03\0', 18)
        return 0

    def libusb_get_string_descriptor_ascii(self, handle, index, buffer, maximum):
        assert index == 3
        C.memmove(buffer, self.serial.encode(), len(self.serial))
        return len(self.serial)

    def libusb_control_transfer(self, handle, request_type, request, value, index, buffer, size, timeout):
        assert index == (4 << 8) | 2
        assert timeout == 1500
        if request_type == 0x21:
            assert (request, value, size) == (1, 2 << 8, 64)
            magic, words, opcode, request_id = struct.unpack_from('<4H', buffer.raw)
            assert magic == 0x4D47
            assert opcode in (17, 18, 19)
            payload = buffer.raw[8:8 + 2 * words]
            property_id = struct.unpack_from('<I', payload)[0]
            assert property_id in (4027, 4029)
            self.last = (opcode, request_id, property_id, payload)
            self.commands.append((opcode, property_id))
            return size
        assert request_type == 0xA1 and request == 0x81
        opcode, request_id, property_id, payload = self.last
        if opcode == 17:
            body = struct.pack('<I', len(self.blobs[property_id]) if self.size_override is None else self.size_override)
        elif opcode == 18:
            _, offset, length = struct.unpack('<III', payload)
            body = self.blobs[property_id][offset:offset + length]
        else:
            body = b''
        body += b'\0' * (len(body) % 2)
        packet = struct.pack('<5H', 0x4252, 1 + len(body) // 2, opcode,
                             request_id + (opcode == self.bad_opcode), 0) + body
        C.memmove(buffer, packet, len(packet))
        return len(packet)

    def libusb_close(self, handle):
        self.closed += 1

    def libusb_exit(self, context):
        self.exited += 1


def test_device_reader_uses_only_bounded_read_opcodes_and_closes_usb(tmp_path, monkeypatch):
    usb = FakeUSB()
    monkeypatch.setattr(alignment, '_usb_library', lambda: usb)
    manifest = alignment.read_device_calibration('TEST', tmp_path)
    assert usb.commands == [(17, 4027), (18, 4027), (19, 4027), (17, 4029), (18, 4029), (19, 4029)]
    assert (usb.closed, usb.exited) == (1, 1)
    assert manifest['serial'] == 'TEST'
    assert alignment.load_alignment(tmp_path, 'TEST').serial == 'TEST'


def test_usb_serial_mismatch_sends_no_property_requests_and_always_closes(tmp_path, monkeypatch):
    usb = FakeUSB(serial='OTHER')
    monkeypatch.setattr(alignment, '_usb_library', lambda: usb)
    with pytest.raises(ValueError, match='serial mismatch'):
        alignment.read_device_calibration('TEST', tmp_path)
    assert usb.commands == []
    assert (usb.closed, usb.exited) == (1, 1)
    assert not (tmp_path / 'manifest.json').exists()


def test_bad_response_identity_finishes_read_transaction_and_closes_usb(tmp_path, monkeypatch):
    usb = FakeUSB(bad_opcode=18)
    monkeypatch.setattr(alignment, '_usb_library', lambda: usb)
    with pytest.raises(ValueError, match='response identity'):
        alignment.read_device_calibration('TEST', tmp_path)
    assert usb.commands == [(17, 4027), (18, 4027), (19, 4027)]
    assert (usb.closed, usb.exited) == (1, 1)


def test_oversize_device_payload_is_not_downloaded_and_still_finishes_transaction(tmp_path, monkeypatch):
    usb = FakeUSB(size_override=1024 * 1024 + 1)
    monkeypatch.setattr(alignment, '_usb_library', lambda: usb)
    with pytest.raises(ValueError, match='size bound'):
        alignment.read_device_calibration('TEST', tmp_path)
    assert usb.commands == [(17, 4027), (19, 4027)]
    assert (usb.closed, usb.exited) == (1, 1)


def registration_evidence():
    markers, points = [], []
    for position, corner in enumerate(((1, 1), (3, 1), (1, 3)), 1):
        u, v = corner
        corners = [[u, v], [u + 1, v], [u + 1, v + 1], [u, v + 1]]
        markers.append({'id': position, 'role': 'position', 'corners': corners})
        for index, (x, y) in enumerate(corners):
            points.append({'marker_id': position, 'position': position, 'corner_index': index,
                           'measured_camera_mm': [(x - 3) * 50, (y - 3) * 50, 100]})
    ok, jpeg = cv2.imencode('.jpg', np.zeros((8, 8, 3), np.uint8))
    assert ok
    return markers, {'marker_correspondences': points}, [{'rgb_jpeg': jpeg}] * 3


def test_registration_validation_checks_observed_corners_without_fitting_parameters(monkeypatch):
    from pybravo.vision import card_reader
    markers, report, snapshots = registration_evidence()
    monkeypatch.setattr(card_reader, 'read_markers', lambda image: {'markers': markers, 'mirrored': False})
    result = alignment.validate_registration(snapshots, report, small_alignment())
    assert result['status'] == 'validated'
    assert result['corners_checked'] == 12
    assert result['positions_checked'] == [1, 2, 3]
    assert result['rms_error_px'] == 0
    assert result['parameters_fitted_to_test_data'] is False


def test_bad_registration_and_insufficient_observations_are_not_validated(monkeypatch):
    from pybravo.vision import card_reader
    markers, report, snapshots = registration_evidence()
    markers[0]['corners'] = (np.asarray(markers[0]['corners']) + 8).tolist()
    monkeypatch.setattr(card_reader, 'read_markers', lambda image: {'markers': markers, 'mirrored': False})
    assert alignment.validate_registration(snapshots, report, small_alignment())['status'] == 'review_required'
    insufficient = alignment.validate_registration(snapshots[:2], report, small_alignment())
    assert insufficient['status'] == 'review_required'
    assert insufficient['corners_checked'] == 0
    assert insufficient['rms_error_px'] is None
