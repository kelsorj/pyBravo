"""Synthetic image evidence must support boundaries independently of deck priors."""

import copy
import json

import numpy as np
import pytest

from experimental.femto_macos import pad_edge_survey as survey


@pytest.fixture
def geometry():
    scene = {"boxes": [{"kind": "pad", "location": 1,
                        "lower_mm": [-40, -30, -10], "upper_mm": [40, 30, 0]}]}
    model = {"machine_to_camera": [[1, 0, 0], [0, 1, 0], [0, 0, -1]],
             "translation_mm": [0, 0, 500], "focal_px": 500.0,
             "radial_k": 0.0, "radial_scale_px": 320.0,
             "principal_point_px": [100, 100]}
    return scene, model


def rectangle_frame(y_shift=0):
    # Independently projected at one pixel/mm by the frontal synthetic camera.
    image = np.full((200, 200), 20.0, dtype=np.float32)
    image[70 + y_shift:131 + y_shift, 60:141] = 180
    return image


def horizontal_prior():
    return {"model_pixels_px": np.column_stack((np.linspace(40, 160, 51), np.full(51, 80))),
            "normals_px": np.tile([0.0, 1.0], (51, 1)), "visible_fraction": 1.0,
            "visible_length_px": 120.0}


@pytest.mark.parametrize("shift", (-8, 0, 9))
def test_boundary_gradient_can_select_displaced_edges_without_preferring_model(shift):
    image = np.full((200, 200), 20.0, dtype=np.float32)
    image[80 + shift:, :] = 180

    result = survey.detect_edge(image, horizontal_prior())

    assert result["accepted"] is True
    assert result["offset_px"] == pytest.approx(shift - 0.5, abs=0.5)
    assert result["support_fraction"] == 1
    assert result["reasons"] == []


def test_blank_image_never_turns_model_outline_into_observed_boundary():
    result = survey.detect_edge(np.full((200, 200), 100), horizontal_prior())

    assert result["accepted"] is False
    assert result["offset_px"] is None
    assert result["reasons"] == ["no_boundary_gradient"]


def test_comparable_parallel_edges_are_ambiguous_even_when_one_matches_model():
    image = np.full((200, 200), 20.0, dtype=np.float32)
    image[80:89, :] = 180

    result = survey.detect_edge(image, horizontal_prior())

    assert result["accepted"] is False
    assert "ambiguous_parallel_boundaries" in result["reasons"]
    assert len(result["candidates"]) == 2


def test_majority_occlusion_cannot_be_promoted_to_a_whole_observed_side():
    image = np.full((200, 200), 20.0, dtype=np.float32)
    image[80:, 130:] = 180

    result = survey.detect_edge(image, horizontal_prior())

    assert result["accepted"] is False
    assert result["support_fraction"] < 0.65


def test_peak_at_search_limit_is_not_a_resolved_boundary():
    image = np.full((200, 200), 20.0, dtype=np.float32)
    image[95:, :] = 180

    result = survey.detect_edge(image, horizontal_prior())

    assert result["accepted"] is False
    assert "peak_at_search_boundary" in result["reasons"]


@pytest.mark.parametrize("field,value", [("visible_fraction", 0.39), ("visible_length_px", 19)])
def test_too_little_visible_edge_is_unresolved(field, value):
    prior = horizontal_prior()
    prior[field] = value

    result = survey.detect_edge(rectangle_frame(), prior)

    assert result["accepted"] is False
    assert result["reasons"] == ["insufficient_visible_edge"]


@pytest.mark.parametrize("bad_image", [np.zeros((2, 2, 3)), np.full((30, 30), np.nan),
                                       np.full((200, 200), -1), np.full((200, 200), 256)])
def test_invalid_contrast_cannot_change_fixed_detection_scale(bad_image):
    with pytest.raises(ValueError, match="image"):
        survey.detect_edge(bad_image, horizontal_prior())


def test_nonunit_normals_cannot_silently_change_search_radius():
    prior = horizontal_prior()
    prior["normals_px"] *= 2

    with pytest.raises(ValueError, match="unit vectors"):
        survey.detect_edge(rectangle_frame(), prior)


def test_out_of_frame_search_is_rejected_instead_of_sampling_zero_padding():
    prior = horizontal_prior()
    prior["model_pixels_px"][:, 1] = 5

    with pytest.raises(ValueError, match="leaves the image"):
        survey.detect_edge(rectangle_frame(), prior)


def test_three_independent_synthetic_frames_produce_boundary_observations(geometry):
    scene, model = geometry

    report = survey.survey_frames([rectangle_frame()] * 3, scene, model, ["a", "b", "c"])

    assert report["distinct_frame_count"] == 3
    assert {edge["accepted"] for edge in report["edges"]} == {True}
    assert report["pads"][0]["full_outline_observed"] is False
    assert report["pads"][0]["all_four_edge_directions_supported"] is True
    assert report["calibrated_depth_available"] is False
    assert report["camera_model_refit"] is False
    assert report["pads"][0]["model_range_mm"] == 500
    assert "not measured depth" in report["pads"][0]["model_range_kind"]
    observations = report["pads"][0]["observations"]
    assert len(observations) > 40
    assert {item["temporal_support_frames"] for item in observations} == {3}
    assert {item["sigma_px"] for item in observations} == {0.5}
    assert json.loads(json.dumps(report, allow_nan=False))["data_kind"].endswith("NOT_DEPTH")


def test_repeated_image_without_source_ids_is_one_temporal_observation(geometry):
    scene, model = geometry

    report = survey.survey_frames([rectangle_frame()] * 8, scene, model)

    assert report["distinct_frame_count"] == 1
    assert report["duplicate_frame_count"] == 7
    assert {edge["accepted"] for edge in report["edges"]} == {False}
    assert report["pads"][0]["observations"] == []


def test_processing_variants_of_one_source_frame_do_not_create_temporal_support(geometry):
    scene, model = geometry
    images = [rectangle_frame(), rectangle_frame() + 1, rectangle_frame() + 2]

    report = survey.survey_frames(images, scene, model, ["source", "source", "source"])

    assert report["distinct_frame_count"] == 1
    assert report["pads"][0]["boundary_supported"] is False


def test_exact_three_quarters_temporal_support_is_sufficient(geometry):
    scene, model = geometry
    images = [rectangle_frame()] * 3 + [np.zeros((200, 200))]

    report = survey.survey_frames(images, scene, model, ["a", "b", "c", "d"])

    assert {edge["accepted"] for edge in report["edges"]} == {True}
    assert {edge["accepted_frames"] for edge in report["edges"]} == {3}


def test_less_than_three_quarters_temporal_support_remains_unresolved(geometry):
    scene, model = geometry
    images = [rectangle_frame()] * 5 + [np.zeros((200, 200))] * 3

    report = survey.survey_frames(images, scene, model, list("abcdefgh"))

    assert {edge["accepted"] for edge in report["edges"]} == {False}
    assert report["pads"][0]["observations"] == []


def test_temporally_moving_boundary_is_rejected_despite_strong_each_frame_support(geometry):
    scene, model = geometry

    report = survey.survey_frames([rectangle_frame(-5), rectangle_frame(), rectangle_frame(5)],
                                  scene, model, ["a", "b", "c"])
    back = next(edge for edge in report["edges"] if edge["side"] == "back")

    assert back["accepted_frames"] == 3
    assert back["accepted"] is False
    assert back["jitter_px"] > 1.5
    assert "temporal_boundary_jitter" in back["reasons"]
    assert back["observations"] == []


def test_partial_visible_pad_is_not_closed_or_called_fully_observed(geometry):
    scene, model = copy.deepcopy(geometry)
    scene["boxes"][0]["lower_mm"][0] = -120
    image = np.full((200, 200), 20.0, dtype=np.float32)
    image[70:131, :141] = 180

    report = survey.survey_frames([image] * 3, scene, model, ["a", "b", "c"])
    left = next(edge for edge in report["edges"] if edge["side"] == "left")

    assert report["pads"][0]["boundary_supported"] is True
    assert report["pads"][0]["full_outline_observed"] is False
    assert left["accepted"] is False
    assert left["clipped"] is True
    assert left["model_segments_px"] == []
    assert left["observations"] == []


def test_invalid_radial_or_behind_camera_rays_do_not_poison_valid_neighbors(geometry):
    _, model = copy.deepcopy(geometry)
    model["radial_k"] = -0.4

    pixels, valid = survey.project_valid_points(model, [[0, 0, 0], [400, 0, 0], [0, 0, 600]])

    assert valid.tolist() == [True, False, False]
    assert pixels[0] == pytest.approx([100, 100])
    assert np.isnan(pixels[1:]).all()


def test_nonpad_scene_geometry_is_not_mistaken_for_a_calibration_pad(geometry):
    scene, model = copy.deepcopy(geometry)
    scene["boxes"].append({"kind": "enclosure", "lower_mm": [-80, -80, -10],
                           "upper_mm": [80, 80, 0]})

    report = survey.survey_frames([rectangle_frame()] * 3, scene, model, ["a", "b", "c"])

    assert [pad["position"] for pad in report["pads"]] == [1]
    assert len(report["edges"]) == 4


@pytest.mark.parametrize("frames,ids", [([], None), ([np.zeros((200, 200))], []),
                                       ([np.zeros((200, 200))], [""])])
def test_invalid_frame_collections_are_rejected(geometry, frames, ids):
    scene, model = geometry

    with pytest.raises(ValueError):
        survey.survey_frames(frames, scene, model, ids)
