"""Metric references must come from image geometry and retain their limitations."""

import copy
import itertools
import json
import math

import cv2
import numpy as np
import pytest

from experimental.femto_macos import metric_reference as metric
from pybravo.vision import deck_cards

MARKER_IDS = (2, 5, 12, 23)
ORIGINS = {1: [0.0, 0.0, 0.0], 2: [150.0, 0.0, 0.4], 5: [150.0, 110.0, 0.2]}
EYE = np.array([120.0, -120.0, 230.0])
FOCAL = 500.0
RADIAL = -0.04


def synthetic_scene(*, mirrored=False, eye=EYE):
    """Project synthetic known geometry independently of the implementation."""
    proper = cv2.Rodrigues(np.array([0.8, 0.12, 0.08]))[0]
    transform = proper @ np.diag([1.0, 1.0, -1.0])
    if mirrored:
        transform = np.diag([-1.0, 1.0, 1.0]) @ transform
    translation = -transform @ eye
    points, markers = [], []
    for marker_id in MARKER_IDS:
        position, role = deck_cards.decode_marker_id(marker_id)
        printed = next(item for item in deck_cards.card_layout(position)["markers"] if item["id"] == marker_id)
        world = np.column_stack((deck_cards.marker_corners_mm(printed), np.zeros(4))) + ORIGINS[position]
        camera = world @ transform.T + translation
        normalized = FOCAL * camera[:, :2] / camera[:, 2:3] / 320.0
        pixels = normalized * (1 + RADIAL * np.sum(normalized ** 2, axis=1, keepdims=True)) * 320 + [320, 288]
        markers.append({"id": marker_id, "position": position, "role": role, "accepted": True})
        points.extend({"marker": marker_id, "world": xyz.tolist(), "pixel": uv.tolist()}
                      for xyz, uv in zip(world, pixels))
    alignment = {"markers": markers, "points": points, "status": "estimated",
                 "provenance": {"source": "synthetic test fixture"}}
    known = {"focal_px": FOCAL, "radial_k": RADIAL, "principal_point_px": [320, 288],
             "machine_to_camera": transform.tolist(), "translation_mm": translation.tolist()}
    return alignment, known


def arrays(alignment):
    return (np.asarray([point["world"] for point in alignment["points"]]),
            np.asarray([point["pixel"] for point in alignment["points"]]))


@pytest.fixture(scope="module")
def exact_reference():
    alignment, known = synthetic_scene()
    return alignment, known, metric.analyze_alignment(alignment)


@pytest.mark.parametrize("mirrored", [False, True])
def test_pose_recovers_camera_position_and_optics_in_either_image_sense(mirrored):
    alignment, known = synthetic_scene(mirrored=mirrored)
    world, pixels = arrays(alignment)

    fitted = metric.fit_camera(world, pixels)

    assert fitted["fit"]["rms_px"] < 1e-6
    assert fitted["camera_position_machine_mm"] == pytest.approx(EYE, abs=1e-4)
    assert fitted["focal_px"] == pytest.approx(FOCAL, abs=1e-4)
    assert fitted["radial_k"] == pytest.approx(RADIAL, abs=1e-6)
    assert fitted["machine_to_camera"] == pytest.approx(np.asarray(known["machine_to_camera"]), abs=1e-6)
    assert np.linalg.det(fitted["proper_rotation"]) == pytest.approx(1.0)
    assert fitted["machine_to_camera_determinant"] == pytest.approx(1 if mirrored else -1)
    assert fitted["mirrored_image"] is mirrored
    assert fitted["parameter_at_bound"] is False
    assert fitted["minimum_training_radial_derivative"] > 0


def test_estimated_ranges_change_with_observed_camera_pose_not_only_known_marker_positions():
    farther_eye = np.array([120.0, -200.0, 330.0])
    alignment, _ = synthetic_scene(eye=farther_eye)
    world, pixels = arrays(alignment)

    fitted = metric.fit_camera(world, pixels)

    assert fitted["camera_position_machine_mm"] == pytest.approx(farther_eye, abs=1e-4)
    assert math.dist(fitted["camera_position_machine_mm"], EYE) > 100


def test_marker_center_projection_and_range_are_not_image_centroids_or_axial_depth(exact_reference):
    alignment, known, report = exact_reference
    selected = [point for point in alignment["points"] if point["marker"] == 2]
    center = np.mean([point["world"] for point in selected], axis=0)
    camera = np.asarray(known["machine_to_camera"]) @ center + known["translation_mm"]
    normalized = FOCAL * camera[:2] / camera[2] / 320.0
    expected_pixel = normalized * (1 + RADIAL * np.dot(normalized, normalized)) * 320 + [320, 288]
    found = next(item for item in report["references"] if item["marker"] == 2)

    assert found["range_mm"] == pytest.approx(np.linalg.norm(center - EYE), abs=1e-4)
    assert found["axial_z_mm"] == pytest.approx(camera[2], abs=1e-4)
    assert found["range_mm"] - found["axial_z_mm"] > 5
    assert found["projected_center_px"] == pytest.approx(expected_pixel, abs=1e-5)
    image_centroid = np.mean([point["pixel"] for point in selected], axis=0)
    assert np.linalg.norm(expected_pixel - image_centroid) > 0.1


def test_exact_fit_still_reports_geometry_derived_references_not_sensor_calibration(exact_reference):
    alignment, _, report = exact_reference

    assert report["status"] == "provisional_reference"
    assert report["validation"]["passed"] is True
    assert report["sensor_calibrated"] is False
    assert report["distance_sensor_calibrated"] is False
    assert report["sensor_depth_measured"] is False
    assert report["production_calibration_written"] is False
    assert report["independent_physical_validation"] is False
    assert {item["source"] for item in report["references"]} == {"known_geometry_and_assumed_optics"}
    assert {item["sensor_depth_measured"] for item in report["references"]} == {False}
    assert {item["is_confidence_interval"] for item in report["references"]} == {False}
    assert {item["range_interval_kind"] for item in report["references"]} == {"diagnostic_sensitivity_extent"}
    assert report["geometry"]["nearly_planar"] is True
    assert report["geometry"]["z_span_mm"] == pytest.approx(0.4)
    assert report["provenance"] == alignment["provenance"]
    assert json.loads(json.dumps(report, allow_nan=False))["distance_sensor_calibrated"] is False


def test_inter_marker_distances_are_explicitly_model_derived_and_use_xyz(exact_reference):
    _, _, report = exact_reference
    centers = {item["marker"]: item["world_mm"] for item in report["references"]}
    pair = next(item for item in report["inter_marker_distances"]
                if (item["from_marker"], item["to_marker"]) == (2, 5))

    assert len(report["inter_marker_distances"]) == len(list(itertools.combinations(MARKER_IDS, 2)))
    assert pair["source"] == "existing_deck_and_printed_label_geometry"
    assert pair["center_distance_mm"] == pytest.approx(math.dist(centers[2], centers[5]))
    assert pair["center_distance_mm"] > math.dist(centers[2][:2], centers[5][:2])


def test_whole_marker_holdouts_refit_without_any_corners_of_the_held_out_marker(monkeypatch):
    alignment, _ = synthetic_scene()
    recorded = []
    original_fit = metric.fit_camera

    def record_fit(world, pixels, center=metric.IMAGE_CENTER):
        recorded.append((np.array(world), np.array(pixels)))
        return original_fit(world, pixels, center=center)

    monkeypatch.setattr(metric, "fit_camera", record_fit)

    report = metric.analyze_alignment(alignment, include_sensitivity=False)

    assert [len(world) for world, _ in recorded] == [16, 12, 12, 12, 12]
    assert [fold["marker"] for fold in report["validation"]["results"]] == sorted(MARKER_IDS)
    withheld = {tuple(point["world"]) for point in alignment["points"] if point["marker"] == 2}
    assert withheld.isdisjoint({tuple(point) for point in recorded[1][0]})
    assert report["validation"]["method"] == "leave_one_whole_marker_out"
    assert report["principal_point_sensitivity"] == []
    assert {item["principal_point_range_min_mm"] for item in report["range_variation"]} == {None}


def test_principal_point_sensitivity_is_reported_without_claiming_a_confidence_interval(exact_reference):
    _, _, report = exact_reference

    assert [variant["principal_point_px"] for variant in report["principal_point_sensitivity"]] == [
        [304.0, 288.0], [336.0, 288.0], [320.0, 273.6], [320.0, 302.4]]
    reference = report["references"][0]
    variation = report["range_variation"][0]
    assert reference["range_min_mm"] <= reference["range_mm"] <= reference["range_max_mm"]
    assert variation["principal_point_range_max_mm"] > variation["principal_point_range_min_mm"]
    assert variation["is_confidence_interval"] is False


@pytest.mark.parametrize("invalid", [np.nan, np.inf, -np.inf])
def test_nonfinite_correspondences_are_refused_before_optimization(invalid):
    alignment, _ = synthetic_scene()
    world, pixels = arrays(alignment)
    pixels[0, 0] = invalid

    with pytest.raises(ValueError, match="finite"):
        metric.fit_camera(world, pixels)


@pytest.mark.parametrize("corrupt", ["world", "pixels"])
def test_collinear_correspondences_cannot_establish_a_metric_camera(corrupt):
    alignment, _ = synthetic_scene()
    world, pixels = arrays(alignment)
    selected = world if corrupt == "world" else pixels
    selected[:, 1:] = 0

    with pytest.raises(ValueError, match="span an area"):
        metric.fit_camera(world, pixels)


def test_too_few_correspondences_do_not_enter_numerical_optimization():
    alignment, _ = synthetic_scene()
    world, pixels = arrays(alignment)

    with pytest.raises(ValueError, match="At least eight"):
        metric.fit_camera(world[:4], pixels[:4])


def test_reference_report_requires_all_four_corners_for_each_accepted_marker():
    alignment, _ = synthetic_scene()
    alignment["points"].pop()

    with pytest.raises(ValueError, match="Exactly four"):
        metric.analyze_alignment(alignment)


def test_rejected_markers_do_not_supply_reference_evidence():
    alignment, _ = synthetic_scene()
    alignment["markers"][0]["accepted"] = False
    alignment["markers"][1]["accepted"] = False

    with pytest.raises(ValueError, match="three distinct accepted"):
        metric.analyze_alignment(alignment)


def test_repeated_accepted_marker_identity_does_not_increase_evidence():
    alignment, _ = synthetic_scene()
    alignment["markers"].append(copy.deepcopy(alignment["markers"][0]))

    with pytest.raises(ValueError, match="unique"):
        metric.analyze_alignment(alignment)


def test_standing_marker_cannot_define_metric_reference_even_when_flagged_accepted():
    alignment, _ = synthetic_scene()
    alignment["markers"][0].update(id=17, position=1, role="standing-back")

    with pytest.raises(ValueError, match="canonical flat"):
        metric.analyze_alignment(alignment)


def test_frontal_planar_target_cannot_establish_focal_length_and_distance_independently():
    alignment, _ = synthetic_scene()
    for point in alignment["points"]:
        point["world"][2] = 0.0
        point["pixel"] = [point["world"][0] - 120 + 320, point["world"][1] - 80 + 288]

    report = metric.analyze_alignment(alignment, include_sensitivity=False)

    assert report["model"]["fit"]["rms_px"] < 1e-4
    assert report["model"]["frontal_plane_focal_distance_ambiguity"] is True
    assert report["validation"]["passed"] is False
    assert report["distance_sensor_calibrated"] is False


@pytest.mark.parametrize("center", [(320,), (320, 288, 0)])
def test_principal_point_requires_exactly_two_coordinates(center):
    alignment, _ = synthetic_scene()
    world, pixels = arrays(alignment)

    with pytest.raises(ValueError, match="exactly two"):
        metric.fit_camera(world, pixels, center=center)


@pytest.mark.parametrize("points,message", [
    ([[0, 0, -1]], "behind"),
    ([[10000, 0, 1]], "radial domain"),
    ([[np.nan, 0, 1]], "finite"),
])
def test_projection_refuses_behind_camera_nonmonotonic_and_nonfinite_points(points, message):
    model = {"machine_to_camera": np.eye(3), "translation_mm": [0, 0, 0],
             "focal_px": 500.0, "radial_k": -0.1, "principal_point_px": [320, 288]}

    with pytest.raises(ValueError, match=message):
        metric.project_model(model, points)


def test_alignment_input_is_not_mutated_by_calculation(exact_reference):
    alignment, _, _ = exact_reference
    original = copy.deepcopy(alignment)

    metric.analyze_alignment(alignment, include_sensitivity=False)

    assert alignment == original
