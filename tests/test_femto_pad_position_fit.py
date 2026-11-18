"""Independent optical boundary evidence may constrain XY, never sensor depth."""

import copy
import json

import numpy as np
import pytest

from experimental.femto_macos.pad_position_fit import fit_pad_position


@pytest.fixture
def model():
    return {"machine_to_camera": [[1, 0, 0], [0, -1, 0], [0, 0, -1]],
            "translation_mm": [0, 0, 500], "focal_px": 500.0,
            "radial_k": 0.0, "radial_scale_px": 320.0,
            "principal_point_px": [320, 288]}


def boundary_samples(shift=(4.0, -6.0)):
    # Independent frontal projection: (u,v) = (320 + 500*x/485,
    # 288 - 500*y/485). The known surface is at world z=15 mm.
    points = [(-40, -20, "left", (1, 0)), (-40, 0, "left", (1, 0)),
              (-40, 20, "left", (1, 0)), (40, -20, "right", (1, 0)),
              (40, 0, "right", (1, 0)), (40, 20, "right", (1, 0)),
              (-30, -30, "back", (0, 1)), (0, -30, "back", (0, 1)),
              (30, -30, "back", (0, 1))]
    return [{"world_mm": [x, y, 15],
             "pixel_px": [320 + 500 * (x + shift[0]) / 485,
                          288 - 500 * (y + shift[1]) / 485],
             "normal_px": list(normal), "edge_id": edge, "sigma_px": 1.0}
            for x, y, edge, normal in points]


def test_independent_rectangle_projection_recovers_xy_at_fixed_height(model):
    result = fit_pad_position(model, [0, 0, 15], boundary_samples())

    assert result["translation_world_mm"] == pytest.approx([4, -6, 0], abs=1e-7)
    assert result["center_world_mm"] == pytest.approx([4, -6, 15], abs=1e-7)
    assert result["range_mm"] == pytest.approx(np.sqrt(4**2 + 6**2 + 485**2))
    assert result["axial_z_mm"] == 485
    assert result["normal_residual_rms_px"] < 1e-7
    assert result["sensor_depth_measured"] is False
    assert result["sensor_calibrated"] is False
    assert result["height_measured"] is False
    assert result["production_calibration_written"] is False
    assert json.loads(json.dumps(result, allow_nan=False))["status"] == "provisional"


def test_along_edge_displacements_do_not_invent_coordinate_observations(model):
    samples = boundary_samples()
    samples[0]["pixel_px"][1] += 35
    samples[1]["pixel_px"][1] -= 22
    samples[6]["pixel_px"][0] += 31

    result = fit_pad_position(model, [0, 0, 15], samples)

    assert result["translation_world_mm"] == pytest.approx([4, -6, 0], abs=1e-7)
    assert result["normal_residual_rms_px"] < 1e-7


def test_densely_duplicating_one_conflicting_edge_does_not_change_its_total_weight(model):
    samples = boundary_samples()
    samples[0]["pixel_px"][0] += 8
    samples[1]["pixel_px"][0] += 8
    samples[2]["pixel_px"][0] += 8
    duplicated = samples + copy.deepcopy(samples[:3]) * 20

    sparse_result = fit_pad_position(model, [0, 0, 15], samples)
    dense_result = fit_pad_position(model, [0, 0, 15], duplicated)

    assert sparse_result["translation_world_mm"][0] == pytest.approx(7.88)
    assert dense_result["translation_world_mm"] == pytest.approx(
        sparse_result["translation_world_mm"], abs=1e-5)


def test_normals_are_directions_and_need_not_be_unit_length(model):
    samples = boundary_samples()
    samples[0]["normal_px"] = [100, 0]
    samples[6]["normal_px"] = [0, -3]

    result = fit_pad_position(model, [0, 0, 15], samples)

    assert result["translation_world_mm"] == pytest.approx([4, -6, 0], abs=1e-7)


def test_two_parallel_edges_do_not_constrain_both_planar_coordinates(model):
    with pytest.raises(ValueError, match="independently constrain"):
        fit_pad_position(model, [0, 0, 15], boundary_samples()[:6])


def test_one_edge_with_many_samples_is_insufficient(model):
    with pytest.raises(ValueError, match="Two distinct"):
        fit_pad_position(model, [0, 0, 15], boundary_samples()[:3] * 10)


def test_translation_outside_search_interval_is_rejected(model):
    with pytest.raises(ValueError, match="search bound"):
        fit_pad_position(model, [0, 0, 15], boundary_samples((20, 0)), max_translation_mm=10)


@pytest.mark.parametrize("center", ([0, 0], [0, 0, float("nan")]))
def test_invalid_center_is_rejected(model, center):
    with pytest.raises(ValueError, match="center"):
        fit_pad_position(model, center, boundary_samples())


@pytest.mark.parametrize("bound", (0, -1, 101, float("nan")))
def test_invalid_translation_bound_is_rejected(model, bound):
    with pytest.raises(ValueError, match="Translation bound"):
        fit_pad_position(model, [0, 0, 15], boundary_samples(), max_translation_mm=bound)


@pytest.mark.parametrize("field,value,match", [
    ("world_mm", [0, 0, 16], "configured pad height"),
    ("world_mm", [0, 0], "dimensions"),
    ("pixel_px", [float("nan"), 100], "finite"),
    ("pixel_px", [-1, 100], "inside the native image"),
    ("pixel_px", [640, 100], "inside the native image"),
    ("normal_px", [0, 0], "nonzero"),
    ("sigma_px", 0, "positive uncertainty"),
    ("edge_id", "", "Two distinct"),
])
def test_invalid_boundary_observations_fail_closed(model, field, value, match):
    samples = boundary_samples()
    samples[0][field] = value

    with pytest.raises(ValueError, match=match):
        fit_pad_position(model, [0, 0, 15], samples)


def test_less_than_four_observations_is_rejected(model):
    with pytest.raises(ValueError, match="four"):
        fit_pad_position(model, [0, 0, 15], boundary_samples()[:3])
