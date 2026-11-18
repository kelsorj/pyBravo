"""Independent geometric invariants for mode-specific factory rays."""
import numpy as np
import pytest

from experimental.femto_macos import factory_geometry as factory

PARAMETERS = (500., 510., 512., 512., .003, -.002, .06, -.01, .001, .01, .002, .0001, .001, -.001)


@pytest.fixture
def wide():
    return factory.FactoryGeometry('wfov-binned', 'TEST', 'calibration-sha', PARAMETERS)


@pytest.mark.parametrize('mode,pixels', [
    ('wfov-binned', [[0, 0], [255.5, 255.5], [511, 511], [200.3, 310.9]]),
    ('nfov', [[0, 0], [319.5, 331.5], [639, 575], [200.3, 310.9]]),
])
def test_distorted_pixel_ray_projection_round_trip_preserves_subpixel_coordinates(mode, pixels):
    geometry = factory.FactoryGeometry(mode, 'TEST', 'sha', PARAMETERS)
    rays, valid = geometry.rays(pixels)
    returned, projected = geometry.project(rays * 713.4)
    assert valid.all()
    assert projected.all()
    np.testing.assert_allclose(returned, pixels, atol=1e-7)
    np.testing.assert_array_equal(rays[:, 2], 1)


def test_binning_and_crop_map_same_full_sensor_location_to_identical_ray():
    parameters = (500., 500., 512., 512., 0., 0., 0., 0., 0., 0., 0., 0., 0., 0.)
    wide = factory.FactoryGeometry('wfov-binned', 'TEST', 'sha', parameters)
    narrow = factory.FactoryGeometry('nfov', 'TEST', 'sha', parameters)
    wide_ray, _ = wide.rays([[255.5, 255.5]])
    narrow_ray, _ = narrow.rays([[319.5, 331.5]])
    np.testing.assert_array_equal(wide_ray, [[0., 0., 1.]])
    np.testing.assert_array_equal(narrow_ray, wide_ray)


def test_axial_z_remains_distinct_from_euclidean_distance(wide):
    rays, valid = wide.rays([[500, 250]])
    assert valid[0]
    xyz = rays[0] * 200
    assert xyz[2] == 200
    assert np.linalg.norm(xyz) > 250


@pytest.mark.parametrize('pixel', [[-1, 0], [0, -1], [512, 0], [0, 512], [np.nan, 4], [3, np.inf]])
def test_outside_or_nonfinite_pixels_never_generate_measurement_rays(wide, pixel):
    rays, valid = wide.rays([pixel])
    assert not valid[0]
    assert np.isnan(rays).all()


@pytest.mark.parametrize('point', [[0, 0, 0], [1, 2, -5], [np.nan, 1, 5]])
def test_projection_rejects_nonfinite_or_behind_camera_points(wide, point):
    pixels, valid = wide.project([point])
    assert not valid[0]
    assert np.isnan(pixels).all()


def test_malformed_coordinate_dimensions_are_rejected(wide):
    with pytest.raises(ValueError, match='x,y'):
        wide.rays([[1, 2, 3]])
    with pytest.raises(ValueError, match='X,Y,Z'):
        wide.project([[1, 2]])


@pytest.mark.parametrize('parameters', [PARAMETERS[:-1], (np.nan, *PARAMETERS[1:]),
                                      (0., *PARAMETERS[1:]), (-1., *PARAMETERS[1:])])
def test_factory_coefficients_must_be_complete_finite_and_physically_possible(parameters):
    with pytest.raises(ValueError):
        factory.FactoryGeometry('wfov-binned', 'TEST', 'sha', parameters)


def test_axial_radial_consistency_accepts_quantization_but_never_claims_physical_accuracy(wide):
    rays, valid = wide.ray_grid()
    depth = np.full(wide.image_shape, 500, np.uint16)
    radial = np.rint(500 * np.linalg.norm(rays, axis=-1)).astype(np.uint16)
    result = factory.check_axial_radial(wide, depth, radial)
    assert valid.all()
    assert result['status'] == 'passed'
    assert result['fraction_within_quantization'] == 1
    assert result['independent_physical_accuracy'] is False
    assert factory.check_axial_radial(wide, depth, radial + 60)['status'] == 'failed'


def test_radial_consistency_requires_enough_valid_samples_and_matching_mode(wide):
    depth = np.zeros(wide.image_shape, np.uint16)
    result = factory.check_axial_radial(wide, depth, depth)
    assert result['status'] == 'failed'
    assert result['samples'] == 0
    assert result['radial_error_rms_mm'] is None
    with pytest.raises(ValueError, match='selected mode'):
        factory.check_axial_radial(wide, np.zeros((576, 640)), np.zeros((576, 640)))


def test_loader_uses_unit_identity_and_documented_field_order(monkeypatch):
    fields = dict(zip(factory.GEOMETRY_FIELDS, PARAMETERS, strict=True))
    record = {'offset': 1234, 'documented_geometry': {
        'grid': {'width': 1024, 'height': 1024, 'crop_row': 0, 'crop_column': 0},
        'pixel_binning': 0, 'camera_model_raw': 2, 'fields': fields}}
    inventory = {'records': [record], 'provenance': {'device': {'serial': 'UNIT-123'}}, 'blob_sha256': 'abc'}
    monkeypatch.setattr(factory, 'inspect_nvram_capture', lambda path: inventory)
    geometry = factory.load_factory_geometry('/synthetic-calibration', 'nfov')
    assert geometry.serial == 'UNIT-123'
    assert geometry.parameters == PARAMETERS
    assert geometry.calibration_sha256 == 'abc'
    assert geometry.provenance()['record_offset'] == 1234
    inventory['records'] = [record, record]
    with pytest.raises(ValueError, match='unambiguous'):
        factory.load_factory_geometry('/synthetic-calibration')
    inventory['records'] = [record]
    record['documented_geometry']['pixel_binning'] = 2
    with pytest.raises(ValueError, match='Unsupported'):
        factory.load_factory_geometry('/synthetic-calibration')
