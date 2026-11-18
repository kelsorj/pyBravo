"""Known pad edges constrain pose without becoming measured sensor depth."""

import copy
import json

import cv2
import numpy as np
import pytest

from experimental.femto_macos import edge_calibration as edge
from pybravo.vision import deck_cards

EYE = np.array([170.0, -150.0, 300.0])
FOCAL = 500.0
RADIAL = -0.04


def synthetic_scene(*, frontal=False):
    origins = {1: np.array([0.0, 0.0, 0.0]), 2: np.array([150.0, 0.0, 0.4]),
               5: np.array([150.0, 110.0, 0.2])}
    rotation = cv2.Rodrigues(np.array([0.8, 0.12, 0.08]))[0] @ np.diag([1.0, 1.0, -1.0])
    eye, radial = EYE, RADIAL
    if frontal:
        origins = {position: value * [1, 1, 0] for position, value in origins.items()}
        rotation, eye, radial = np.diag([1.0, 1.0, -1.0]), np.array([120.0, 100.0, 500.0]), 0.0

    def project(world):
        camera = (np.asarray(world) - eye) @ rotation.T
        normalized = FOCAL * camera[:, :2] / camera[:, 2:3] / 320
        return normalized * (1 + radial * np.sum(normalized ** 2, axis=1, keepdims=True)) * 320 + [320, 288]

    markers, points = [], []
    for marker_id in (2, 5, 12, 23):
        position, role = deck_cards.decode_marker_id(marker_id)
        printed = next(item for item in deck_cards.card_layout(position)["markers"] if item["id"] == marker_id)
        world = np.column_stack((deck_cards.marker_corners_mm(printed), np.zeros(4))) + origins[position]
        markers.append({"id": marker_id, "position": position, "role": role, "accepted": True})
        points.extend({"marker": marker_id, "world": xyz.tolist(), "pixel": pixel.tolist()}
                      for xyz, pixel in zip(world, project(world), strict=True))
    near_left = origins[2] + [-2.74, -2.73, 0]
    near_right = near_left + [133.22, 0, 0]
    far_left = origins[5] + [-2.74, -2.73, 0]
    far_right = far_left + [133.22, 0, 0]
    near_front = near_left + [0, 90.93, 0]
    endpoints = {"orange_near": [near_right, near_left], "orange_far": [far_right, far_left],
                 "red_near": [near_front, near_left]}
    edges = [{"id": name, "world_endpoints_mm": np.asarray(world).tolist(),
              "pixel_endpoints_px": project(world).tolist(), "sigma_px": 3.0}
             for name, world in endpoints.items()]
    alignment = {"markers": markers, "points": points, "status": "estimated",
                 "provenance": {"source": "synthetic geometry only"}}
    return alignment, edges


@pytest.fixture(scope="module")
def exact_report():
    alignment, edges = synthetic_scene()
    return alignment, edges, edge.analyze_edges(alignment, edges)


def test_exact_marker_and_pad_edge_geometry_recovers_known_camera(exact_report):
    _, _, report = exact_report
    model = report["combined"]["model"]

    assert model["camera_position_machine_mm"] == pytest.approx(EYE, abs=1e-4)
    assert model["focal_px"] == pytest.approx(FOCAL, abs=1e-4)
    assert model["radial_k"] == pytest.approx(RADIAL, abs=1e-6)
    assert model["fit"]["rms_px"] < 1e-6
    assert report["combined"]["marker_fit"]["rms_px"] < 1e-6
    assert report["local_validation_passed"] is True
    assert [item["model_length_mm"] for item in report["edges"]] == pytest.approx([133.22, 133.22, 90.93])


def test_perfect_geometry_checks_never_claim_sensor_calibration(exact_report):
    alignment, _, report = exact_report

    assert report["sensor_calibrated"] is False
    assert report["calibrated_depth_available"] is False
    assert report["sensor_depth_measured"] is False
    assert report["production_calibration_written"] is False
    assert report["independent_physical_validation"] is False
    assert {item["sensor_distance_measured"] for item in report["edges"]} == {False}
    assert report["provenance"] == alignment["provenance"]
    assert json.loads(json.dumps(report, allow_nan=False))["sensor_calibrated"] is False


def test_shared_red_orange_corner_is_one_observation_without_precision_gain(exact_report):
    _, _, report = exact_report
    corners = report["edge_corner_observations"]
    shared = next(item for item in corners if item["shared_observation_count"] == 2)

    assert len(corners) == 5
    assert set(shared["source_edges"]) == {"orange_near", "red_near"}
    assert shared["sigma_px"] == 3.0
    assert shared["world_mm"] == pytest.approx([147.26, -2.73, 0.4])


def test_edge_holdout_reports_the_corner_still_observed_by_another_edge(exact_report):
    _, _, report = exact_report
    holdouts = {item["edge"]: item for item in report["edge_holdouts"]}

    assert holdouts["orange_near"]["shared_endpoints_retained"] == 1
    assert holdouts["orange_far"]["shared_endpoints_retained"] == 0
    assert holdouts["red_near"]["shared_endpoints_retained"] == 1
    assert max(item["prediction"]["rms_px"] for item in holdouts.values()) < 1e-6


def test_whole_marker_and_edge_holdouts_refit_only_the_remaining_observations(monkeypatch):
    alignment, edges = synthetic_scene()
    calls = []
    fit = edge.fit_weighted_camera

    def record(world, pixels, sigma_px):
        calls.append((np.array(world), np.array(pixels), np.array(sigma_px)))
        return fit(world, pixels, sigma_px)

    monkeypatch.setattr(edge, "fit_weighted_camera", record)
    report = edge.analyze_edges(alignment, edges)

    assert [len(world) for world, _, _ in calls] == [21, 17, 17, 17, 17, 20, 19, 20]
    withheld = {tuple(point["world"]) for point in alignment["points"] if point["marker"] == 2}
    assert withheld.isdisjoint({tuple(point) for point in calls[1][0]})
    assert [item["marker"] for item in report["marker_holdouts"]] == [2, 5, 12, 23]
    assert {tuple(point) for point in edges[1]["world_endpoints_mm"]}.isdisjoint(
        {tuple(point) for point in calls[6][0]})


def test_large_uncertainty_reduces_influence_of_an_inaccurate_endpoint():
    alignment, edges = synthetic_scene()
    world = np.asarray([point["world"] for point in alignment["points"]] + [edges[0]["world_endpoints_mm"][0]])
    pixels = np.asarray([point["pixel"] for point in alignment["points"]] + [edges[0]["pixel_endpoints_px"][0]])
    pixels[-1] += [12, -9]
    equal_sigma = np.ones(len(world))
    uncertain_sigma = equal_sigma.copy()
    uncertain_sigma[-1] = 100

    equal_fit = edge.fit_weighted_camera(world, pixels, equal_sigma)
    uncertain_fit = edge.fit_weighted_camera(world, pixels, uncertain_sigma)

    equal_error = np.linalg.norm(np.asarray(equal_fit["camera_position_machine_mm"]) - EYE)
    uncertain_error = np.linalg.norm(np.asarray(uncertain_fit["camera_position_machine_mm"]) - EYE)
    assert uncertain_error < equal_error / 20
    assert uncertain_error < 0.1


def test_frontal_plane_does_not_pass_metric_validation_despite_small_pixel_error():
    alignment, edges = synthetic_scene(frontal=True)

    report = edge.analyze_edges(alignment, edges)

    assert report["combined"]["model"]["fit"]["rms_px"] < 1e-5
    assert report["combined"]["model"]["frontal_plane_focal_distance_ambiguity"] is True
    assert report["local_validation_passed"] is False
    assert report["sensor_calibrated"] is False


@pytest.mark.parametrize("sigma", [0, -1, np.nan, np.inf])
def test_invalid_marker_uncertainty_is_refused_before_fit(sigma):
    alignment, edges = synthetic_scene()

    with pytest.raises(ValueError, match="finite and positive"):
        edge.analyze_edges(alignment, edges, marker_sigma_px=sigma)


@pytest.mark.parametrize("sigma", [0, 0.01, 101, np.nan, np.inf])
def test_invalid_edge_uncertainty_is_refused_before_fit(sigma):
    alignment, edges = synthetic_scene()
    edges[0]["sigma_px"] = sigma

    with pytest.raises(ValueError, match="finite|uncertainty"):
        edge.analyze_edges(alignment, edges)


def test_duplicate_edge_id_cannot_increase_evidence():
    alignment, edges = synthetic_scene()
    edges.append(copy.deepcopy(edges[0]))

    with pytest.raises(ValueError, match="unique"):
        edge.analyze_edges(alignment, edges)


def test_no_edges_cannot_be_reported_as_an_edge_calibration():
    alignment, _ = synthetic_scene()

    with pytest.raises(ValueError, match="At least one"):
        edge.analyze_edges(alignment, [])


@pytest.mark.parametrize("key,value", [
    ("world_endpoints_mm", [[0, 0, 0], [0, 0, 0]]),
    ("pixel_endpoints_px", [[10, 10], [10, 10]]),
    ("pixel_endpoints_px", [[10, 10], [640, 10]]),
    ("pixel_endpoints_px", [[10, 10], [-1, 10]]),
    ("world_endpoints_mm", [[0, 0, 0], [np.nan, 0, 0]]),
    ("pixel_endpoints_px", [[10, 10], [20, np.inf]]),
    ("world_endpoints_mm", [[0, 0], [1, 1]]),
])
def test_malformed_or_degenerate_edges_are_refused(key, value):
    alignment, edges = synthetic_scene()
    edges[0][key] = value

    with pytest.raises(ValueError):
        edge.analyze_edges(alignment, edges)


@pytest.mark.parametrize("sigma", [np.ones(3), np.zeros(16), np.full(16, np.nan)])
def test_weighted_fit_requires_positive_uncertainty_for_every_observation(sigma):
    alignment, _ = synthetic_scene()
    world = np.asarray([point["world"] for point in alignment["points"]])
    pixels = np.asarray([point["pixel"] for point in alignment["points"]])

    with pytest.raises(ValueError, match="positive pixel uncertainty"):
        edge.fit_weighted_camera(world, pixels, sigma)
