"""Quality observations must not turn precision into a claim of accuracy."""
from types import SimpleNamespace

import numpy as np
import pytest

from experimental.femto_macos.depth_quality import coverage, point_quality


def sample(z, at=10., amplitude=None):
    return (None, np.full((7, 7), z, np.uint16), 1., at, amplitude)


def geometry(ray, valid=True):
    return SimpleNamespace(rays=lambda pixels: (np.array([ray], float), np.array([valid])))


def test_wide_coverage_reports_illuminated_circle_separately_from_square():
    y, x = np.indices((32, 32))
    disk = ((x + .5 - 16) / 16) ** 2 + ((y + .5 - 16) / 16) ** 2 <= 1
    depth = np.where(disk, 300, 0).astype(np.uint16)
    result = coverage(depth, 'wfov-binned')
    assert result['valid_depth_fraction'] == pytest.approx(np.mean(disk))
    assert result['valid_depth_fraction'] < .8
    assert result['valid_within_illumination_fraction'] == 1
    assert result['valid_center_fraction'] == 1


def test_narrow_coverage_does_not_apply_wide_circle_assumption():
    result = coverage(np.array([[0, 300], [300, 0]], np.uint16), 'nfov')
    assert result == {'valid_depth_fraction': .5}


def test_minimum_distance_uses_radial_range_instead_of_axial_z():
    selected = sample(200)
    result = point_quality(3, 3, selected, [sample(200, 8), sample(200, 9), selected],
                           geometry([1.5, 0, 1]), 250)
    assert result['camera_xyz_mm'] == [300, 0, 200]
    assert result['radial_distance_mm'] == pytest.approx(np.hypot(300, 200))
    assert result['below_minimum_specified_range'] is False
    assert 'below_specified_range' not in result['quality_flags']
    assert result['stable_local_measurement'] is True


def test_below_minimum_range_is_flagged_even_when_temporally_stable():
    selected = sample(200)
    result = point_quality(3, 3, selected, [sample(200, 8), sample(200, 9), selected],
                           geometry([0, 0, 1]), 250)
    assert result['below_minimum_specified_range'] is True
    assert 'below_specified_range' in result['quality_flags']
    assert result['stable_local_measurement'] is False


def test_temporal_sample_variation_never_claims_absolute_accuracy():
    selected = sample(402)
    history = [sample(999, 7.9), sample(400, 8), sample(401, 9), selected, sample(999, 10.1)]
    result = point_quality(3, 3, selected, history, geometry([0, 0, 1]), 250)
    assert result['temporal_samples'] == 3
    assert result['temporal_z_std_mm'] == 1
    assert result['temporal_z_range_mm'] == 2
    assert result['accuracy_mm'] is None
    assert 'not independently verified' in result['uncertainty_note']


def test_hole_remains_invalid_despite_healthy_neighbors_and_past_returns():
    selected = sample(400)
    selected[1][3, 3] = 0
    result = point_quality(3, 3, selected, [sample(400, 8), sample(400, 9), selected],
                           geometry([0, 0, 1]), 250)
    assert 'no_depth_return' in result['quality_flags']
    assert result['stable_local_measurement'] is False
    assert 'radial_distance_mm' not in result
    assert result['temporal_samples'] == 2


def test_invalid_lens_ray_does_not_produce_xyz_or_range():
    selected = sample(400)
    result = point_quality(3, 3, selected, [sample(400, 8), sample(400, 9), selected],
                           geometry([np.nan, np.nan, 1], False), 250)
    assert 'invalid_factory_ray' in result['quality_flags']
    assert 'camera_xyz_mm' not in result
    assert 'radial_distance_mm' not in result
    assert result['stable_local_measurement'] is False


def test_missing_geometry_and_sparse_boundary_neighborhood_are_visible():
    selected = sample(0, amplitude=np.full((7, 7), 90, np.uint16))
    selected[1][3, 3] = 400
    selected[1][3, 4] = 700
    result = point_quality(3, 3, selected, [selected], None, 250)
    assert result['neighborhood_valid_fraction'] == 2 / 25
    assert result['amplitude_raw'] == 90
    assert result['temporal_z_std_mm'] is None
    assert set(result['quality_flags']) == {
        'sparse_neighborhood', 'surface_boundary_or_local_depth_variation',
        'insufficient_temporal_samples', 'factory_geometry_unavailable'}


def test_edge_pixel_patch_does_not_wrap_into_opposite_image_edge():
    selected = sample(400)
    selected[1][-1, -1] = 0
    result = point_quality(0, 0, selected, [selected], None, 250)
    assert result['neighborhood_valid_fraction'] == 1


def test_unstable_temporal_returns_are_flagged():
    selected = sample(400)
    result = point_quality(3, 3, selected, [sample(390, 8), sample(410, 9), selected],
                           geometry([0, 0, 1]), 250)
    assert result['temporal_z_std_mm'] == 10
    assert 'temporal_variation' in result['quality_flags']
    assert result['stable_local_measurement'] is False
