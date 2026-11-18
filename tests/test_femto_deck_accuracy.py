"""Synthetic metric evidence tests independent deck validation constraints."""
import json

import cv2
import numpy as np
import pytest
import yaml

from experimental.femto_macos import deck_accuracy as deck
from experimental.femto_macos.factory_geometry import FactoryGeometry


@pytest.fixture
def geometry():
    return FactoryGeometry('wfov-binned', 'TEST', 'sha',
                           (500., 500., 512., 512., 0., 0., 0., 0., 0., 0., 0., 0., 0., 0.))


@pytest.fixture
def profile_path(tmp_path):
    path = tmp_path / 'profile.yaml'
    path.write_text(yaml.safe_dump({'teachpoints': {
        str(i): {'x': 11 + 137 * ((i - 1) % 3), 'y': 23 + 91 * ((i - 1) // 3), 'z': 40}
        for i in range(1, 10)}}))
    return path


def snapshot(sequence=1, **metadata):
    return {'depth_mm': np.full((512, 512), 640, np.uint16),
            'amplitude': np.full((512, 512), 100, np.uint16),
            'metadata': {'serial': 'TEST', 'depth_mode': 'wfov-binned', 'depth_quantity': 'axial_z',
                         'raw_sha256': 'raw-%d' % sequence, 'depth_sequence': sequence, **metadata}}


@pytest.fixture
def analysis(monkeypatch, geometry, profile_path):
    monkeypatch.setattr(deck, 'load_factory_geometry', lambda *args: geometry)
    monkeypatch.setattr(deck, 'detect_temporal_markers', lambda frames: ([], []))
    return lambda frames: deck.analyze_deck_snapshots(frames, profile_path, '/synthetic-calibration')


@pytest.mark.parametrize('metadata', [
    {'serial': 'OTHER'}, {'depth_mode': 'nfov'}, {'depth_quantity': 'radial'},
    {'calibration_sha256': 'different'},
])
def test_analysis_refuses_wrong_camera_mode_quantity_or_calibration(analysis, metadata):
    with pytest.raises(ValueError):
        analysis([snapshot(**metadata)])


def test_duplicate_raw_evidence_cannot_satisfy_temporal_support(analysis):
    result = analysis([snapshot(1), snapshot(2, raw_sha256='raw-1'), snapshot(3, raw_sha256='raw-1')])
    assert result['status'] == 'unresolved'
    assert result['frame_count'] == 1
    assert result['duplicate_frames'] == 2
    assert result['depth_scale_fitted'] is False
    assert result['production_calibration_written'] is False


def test_missing_identity_falls_back_to_content_hash_instead_of_counting_duplicates(analysis):
    first, second = snapshot(1), snapshot(2)
    first['metadata'].pop('raw_sha256')
    second['metadata'].pop('raw_sha256')
    assert analysis([first, second])['frame_count'] == 1


def test_capture_cannot_cross_connection_generations(analysis):
    with pytest.raises(ValueError, match='generations'):
        analysis([snapshot(1, generation=1), snapshot(2, generation=2)])


@pytest.mark.parametrize('second_stream', ['new-process', None])
def test_analysis_rejects_different_or_partly_missing_stream_identity(analysis, second_stream):
    with pytest.raises(ValueError, match='camera streams'):
        analysis([snapshot(1, generation=1, stream_id='old-process'),
                  snapshot(2, generation=1, stream_id=second_stream)])


def test_legacy_burst_with_no_stream_identity_remains_readable(analysis):
    result = analysis([snapshot(1), snapshot(2), snapshot(3)])
    assert result['frame_count'] == 3
    assert result['status'] == 'unresolved'


def test_nested_factory_provenance_must_match_supplied_calibration(analysis):
    with pytest.raises(ValueError, match='factory geometry'):
        analysis([snapshot(factory_geometry={'calibration_blob_sha256': 'other-unit'})])


def test_numeric_arrays_require_native_uint16_geometry(analysis):
    frame = snapshot()
    frame['depth_mm'] = frame['depth_mm'].astype(np.float32)
    with pytest.raises(ValueError, match='uint16'):
        analysis([frame])
    frame = snapshot()
    frame['amplitude'] = np.zeros((512, 511), np.uint16)
    with pytest.raises(ValueError, match='uint16'):
        analysis([frame])


def test_metadata_json_bytes_have_same_identity_checks(analysis):
    frame = snapshot()
    frame['metadata_json'] = np.frombuffer(json.dumps(frame.pop('metadata')).encode(), np.uint8)
    assert analysis([frame])['frame_count'] == 1
    frame['metadata_json'] = b'[]'
    with pytest.raises(ValueError, match='metadata must be an object'):
        analysis([frame])


def marker(corners=None, role='position'):
    return {'id': 1, 'position': 1, 'role': role,
            'corners': corners or [[100, 100], [110, 100], [110, 110], [100, 110]]}


def test_contrast_variants_do_not_create_extra_temporal_marker_votes(monkeypatch):
    monkeypatch.setattr(deck, 'read_markers', lambda image: {'markers': [marker()], 'mirrored': False})
    accepted, rejected = deck.detect_temporal_markers([np.ones((20, 20), np.uint16)])
    assert accepted == []
    assert rejected[0]['temporal_frames'] == 1
    assert rejected[0]['reasons'] == ['insufficient_distinct_temporal_support']


@pytest.mark.parametrize('mirrored,role', [(True, 'position'), (False, 'standing-0')])
def test_mirrored_and_standing_markers_are_excluded_from_metric_votes(monkeypatch, mirrored, role):
    monkeypatch.setattr(deck, 'read_markers', lambda image: {'markers': [marker(role=role)], 'mirrored': mirrored})
    assert deck.detect_temporal_markers([np.ones((20, 20), np.uint16)] * 3) == ([], [])


def test_three_distinct_frames_support_one_marker_without_inflating_votes(monkeypatch):
    monkeypatch.setattr(deck, 'read_markers', lambda image: {'markers': [marker()], 'mirrored': False})
    accepted, rejected = deck.detect_temporal_markers([np.ones((20, 20), np.uint16)] * 3)
    assert rejected == []
    assert accepted[0]['temporal_frames'] == 3
    assert accepted[0]['frame_indices'] == [0, 1, 2]


def test_factory_pose_preserves_metric_lengths_and_machine_handedness(geometry):
    world = np.array([[x, y, z] for x in (-80, 80) for y in (-60, 60) for z in (0, 30)], float)
    expected_rotation = cv2.Rodrigues(np.array([.15, -.25, .05]))[0] @ np.diag([1, 1, -1])
    expected_translation = np.array([10, 20, 600])
    pixels, valid = geometry.project(world @ expected_rotation.T + expected_translation)
    assert valid.all()

    result = deck.fit_factory_pose(world, pixels, geometry)

    rotation = np.asarray(result['machine_to_camera'])
    np.testing.assert_allclose(rotation.T @ rotation, np.eye(3), atol=1e-10)
    np.testing.assert_allclose(rotation, expected_rotation, atol=1e-7)
    np.testing.assert_allclose(result['translation_mm'], expected_translation, atol=1e-6)
    assert result['machine_to_camera_determinant'] == pytest.approx(-1)
    assert result['rms_px'] < 1e-7
    assert np.linalg.norm((world[0] - world[-1]) @ rotation.T) == pytest.approx(np.linalg.norm(world[0] - world[-1]))


def test_pose_requires_sufficient_finite_correspondences(geometry):
    with pytest.raises(ValueError, match='eight'):
        deck.fit_factory_pose(np.zeros((7, 3)), np.zeros((7, 2)), geometry)
    with pytest.raises(ValueError, match='finite'):
        deck.fit_factory_pose(np.full((8, 3), np.nan), np.zeros((8, 2)), geometry)


def test_measured_plane_rejects_background_outliers_without_forcing_cad_height():
    x, y = np.meshgrid(np.linspace(-30, 30, 12), np.linspace(-20, 20, 10))
    plane = np.column_stack([x.ravel(), y.ravel(), 611 + .05 * x.ravel()])
    outliers = plane[:20].copy()
    outliers[:, 2] += 100
    result = deck.fit_depth_plane(np.vstack([plane, outliers]))
    assert result['inliers'] == len(plane)
    assert result['center_camera_mm'][2] == pytest.approx(611)
    assert result['rms_mm'] < 1e-8


def test_plane_fit_refuses_a_line_or_insufficient_points():
    with pytest.raises(ValueError, match='forty'):
        deck.fit_depth_plane(np.zeros((39, 3)))
    line = np.column_stack([np.arange(100), np.zeros(100), np.full(100, 600)])
    with pytest.raises(ValueError, match='plane|line'):
        deck.fit_depth_plane(line)


def test_whole_positions_are_held_out_and_flat_depth_cannot_invent_edges(monkeypatch, geometry, profile_path):
    translation = np.array([-150, -120, 600.])
    rotation = np.diag([1, 1, -1])
    markers = []
    for position in (1, 2, 3):
        item = {'id': position, 'position': position, 'role': 'position',
                'corners': [[0, 0]] * 4, 'temporal_frames': 3}
        origin = [11 + 137 * (position - 1) - 14.38, 23 - 11.24, -40]
        world = np.array([p['world'] for p in deck.marker_points(item, origin)])
        item['corners'] = geometry.project(world @ rotation.T + translation)[0].tolist()
        markers.append(item)
    monkeypatch.setattr(deck, 'load_factory_geometry', lambda *args: geometry)
    monkeypatch.setattr(deck, 'detect_temporal_markers', lambda frames: (markers, []))

    result = deck.analyze_deck_snapshots([snapshot(1), snapshot(2), snapshot(3)], profile_path, '/synthetic')

    assert result['status'] == 'limited'
    assert result['summary']['complete_measured_outlines'] == 0
    assert result['summary']['accepted_physical_edges'] == 0
    assert result['summary']['heldout_positions_passed'] == 3
    for held in result['position_holdouts']:
        assert held['position'] not in held['training_positions']
        assert len(held['training_positions']) == 2
    assert result['depth_scale_fitted'] is False


def test_measured_outline_lengths_are_observed_and_never_forced_to_cad_dimensions():
    box = {'lower_mm': [0, 0, -35], 'upper_mm': [133.22, 90.93, 0]}
    pose = {'machine_to_camera': np.diag([1, 1, -1]).tolist(), 'translation_mm': [0, 0, 500]}
    edges = [
        {'side': 'back', 'accepted': True, 'line_origin_camera_mm': [0, 0, 500],
         'line_direction_camera': [1, 0, 0], 'canonical_length_mm': 133.22},
        {'side': 'front', 'accepted': True, 'line_origin_camera_mm': [0, 90.93, 500],
         'line_direction_camera': [1, 0, 0], 'canonical_length_mm': 133.22},
        {'side': 'left', 'accepted': True, 'line_origin_camera_mm': [0, 0, 500],
         'line_direction_camera': [0, 1, 0], 'canonical_length_mm': 90.93},
        {'side': 'right', 'accepted': True, 'line_origin_camera_mm': [135.22, 0, 500],
         'line_direction_camera': [0, 1, 0], 'canonical_length_mm': 90.93},
    ]
    measured = deck._measure_outline(edges, box, pose)
    assert measured['status'] == 'measured'
    assert measured['lengths'][0]['measured_mm'] == pytest.approx(135.22)
    assert measured['lengths'][0]['error_mm'] == pytest.approx(2.)
    np.testing.assert_allclose(measured['center_error_xyz_mm'], [1, 0, 0], atol=1e-10)

    partial = deck._measure_outline([edges[0], edges[2], edges[3]], box, pose)
    assert partial['status'] == 'partial'
    assert len(partial['lengths']) == 1
    assert partial['lengths'][0]['measured_mm'] == pytest.approx(135.22)
    unresolved = deck._measure_outline(edges[:2], box, pose)
    assert unresolved['status'] == 'unresolved'
    assert unresolved['lengths'] == []
