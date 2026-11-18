"""Signal repeatability and image-derived range must not become depth accuracy."""

import copy
import hashlib
import json

import numpy as np
import pytest

from experimental.femto_macos import range_signal_survey as survey


def test_candidate_companding_keeps_sign_and_three_tap_phase_explicit():
    codes = np.array([100, 0, 0, 1124, 0, 0, 256, 384, 1023], dtype=np.uint16)[:, None, None]

    phasors = survey.candidate_phasors(codes)

    assert phasors[:, 0, 0] == pytest.approx([200, -200, -16320 + 1j * np.sqrt(3) * 15808])


@pytest.mark.parametrize("codes", [
    np.zeros((8, 2, 2), dtype=np.uint16),
    np.zeros((9, 2), dtype=np.uint16),
    np.zeros((9, 2, 2), dtype=float),
    np.full((9, 2, 2), 2048, dtype=np.uint16),
    np.full((9, 2, 2), -1, dtype=np.int16),
])
def test_invalid_candidate_codewords_are_rejected(codes):
    with pytest.raises(ValueError, match="Candidate"):
        survey.candidate_phasors(codes)


def test_circular_phase_repeatability_handles_wrapping_at_pi():
    signals = 300 * np.exp(1j * np.array([np.pi - 0.02, -np.pi, -np.pi + 0.02]))[:, None]

    stats = survey.circular_repeatability(signals)

    expected_sd = np.sqrt(-2 * np.log((1 + 2 * np.cos(0.02)) / 3))
    assert stats["temporal_sd"] == pytest.approx([expected_sd])
    assert abs(stats["mean_phase"][0]) == pytest.approx(np.pi)
    assert stats["mean_amplitude"] == pytest.approx([100])
    assert stats["qualified"].tolist() == [True]


def test_one_weak_frame_excludes_pixel_even_if_mean_amplitude_is_high():
    signals = np.array([[300 + 0j, 30 + 0j], [3 + 0j, 30 + 0j], [300 + 0j, 30 + 0j]])

    stats = survey.circular_repeatability(signals)

    assert stats["qualified"].tolist() == [False, True]
    assert stats["mean_amplitude"][0] > 10
    assert stats["temporal_sd"][1] == 0


@pytest.mark.parametrize("signals,threshold", [
    (np.ones((2, 3), complex), 10),
    (np.ones((3, 3), float), 10),
    (np.full((3, 3), complex(float("nan"), 0)), 10),
    (np.ones((3, 3), complex), 0),
    (np.ones((3, 3), complex), float("inf")),
])
def test_repeatability_rejects_insufficient_or_invalid_input(signals, threshold):
    with pytest.raises(ValueError):
        survey.circular_repeatability(signals, amplitude_floor=threshold)


def pad_summary(position, distance, noise, *, eligible=True, count=30):
    return {"position": position, "model_range_mm": distance,
            "eligible_for_range_comparison": eligible,
            "interior": [{"qualified_signal_pixels": count,
                          "median_temporal_phase_sd_radians": noise} for _ in range(3)]}


def test_farther_pads_can_be_less_noisy_without_becoming_an_accuracy_claim():
    pads = [pad_summary(1, 100, 0.4), pad_summary(2, 200, 0.3),
            pad_summary(3, 300, 0.2), pad_summary(4, 400, 0.1)]

    association = survey.range_associations(pads)[0]

    assert association["independent_pad_count"] == 4
    assert association["available"] is True
    assert association["spearman_range_temporal_noise"] == pytest.approx(-1)
    assert association["near_positions"] == [1, 2]
    assert association["far_positions"] == [3, 4]
    assert association["far_to_near_phase_noise_ratio"] == pytest.approx(3 / 7)
    assert association["distance_accuracy_trend_established"] is False
    assert "material" in association["interpretation"]
    json.dumps(association, allow_nan=False)


def test_many_pixels_in_two_pads_are_still_only_two_independent_regions():
    pads = [pad_summary(1, 100, 0.1, count=20000), pad_summary(2, 500, 0.4, count=20000)]

    association = survey.range_associations(pads)[0]

    assert association["available"] is False
    assert association["independent_pad_count"] == 2
    assert "three independent" in association["reason"]


def test_unsupported_and_poor_signal_regions_cannot_complete_a_distance_trend():
    pads = [pad_summary(1, 100, 0.1), pad_summary(2, 200, 0.2),
            pad_summary(3, 300, 0.3, eligible=False), pad_summary(4, 400, 0.4, count=24)]

    association = survey.range_associations(pads)[0]

    assert association["available"] is False
    assert association["positions"] == [1, 2]


@pytest.mark.parametrize("distances,noises", [([100, 100, 100], [0.1, 0.2, 0.3]),
                                              ([100, 200, 300], [0.1, 0.1, 0.1])])
def test_insufficient_range_or_noise_variation_has_no_association(distances, noises):
    pads = [pad_summary(position, distance, noise)
            for position, (distance, noise) in enumerate(zip(distances, noises, strict=True), 1)]

    association = survey.range_associations(pads)[0]

    assert association["available"] is False
    assert "variation is insufficient" in association["reason"]


def test_zero_near_noise_has_no_infinite_ratio():
    pads = [pad_summary(1, 100, 0), pad_summary(2, 200, 0.1), pad_summary(3, 300, 0.2)]

    association = survey.range_associations(pads)[0]

    assert association["available"] is True
    assert association["far_to_near_phase_noise_ratio"] is None
    json.dumps(association, allow_nan=False)


@pytest.fixture
def geometry():
    model = {"machine_to_camera": [[1, 0, 0], [0, 1, 0], [0, 0, -1]],
             "translation_mm": [0, 0, 500], "focal_px": 500.0,
             "radial_k": 0.0, "radial_scale_px": 320.0,
             "principal_point_px": [320, 288], "camera_position_machine_mm": [0, 0, 500]}
    scene = {"boxes": [{"kind": "pad", "location": 1,
                        "lower_mm": [-60, -40, -10], "upper_mm": [60, 40, 0]}]}
    origins = {"1": [-60, -40, 0]}
    return scene, model, origins


def edge_support(*sides):
    pixels = {"back": [[x, 248] for x in range(270, 371, 5)],
              "front": [[x, 328] for x in range(270, 371, 5)],
              "left": [[260, y] for y in range(258, 319, 5)],
              "right": [[380, y] for y in range(258, 319, 5)]}
    return {"edges": [{"position": 1, "id": f"pad/1/{side}", "accepted": True}
                      | {"measured_pixels_px": pixels[side]} for side in sides], "pads": []}


def test_two_adjacent_edges_qualify_inset_surface_without_claiming_full_outline(geometry):
    scene, model, origins = geometry

    region = survey.build_regions(scene, model, origins, edge_support("back", "left"))[0]

    assert region["eligible_for_range_comparison"] is True
    assert region["full_outline_observed"] is False
    assert region["model_range_mm"] == 500
    assert not np.any(region["interior_mask"] & region["edge_band_mask"])
    assert not np.any(region["interior_mask"] & region["marker_mask"])
    assert region["marker_mask"].sum() > 100
    assert region["edge_band_mask"].sum() > 100
    assert region["interior_mask"].sum() > 100
    # Independent projection puts the left edge at u=260, top at v=248.
    assert not region["edge_band_mask"][248, 320]
    assert region["edge_band_mask"][249, 320]
    assert not region["interior_mask"][250, 320]
    assert not region["candidate_surface_mask"][247, 320]


@pytest.mark.parametrize("sides", [(), ("back",), ("back", "front"), ("left", "right")])
def test_absent_single_or_parallel_sides_do_not_qualify_primary_range_comparison(geometry, sides):
    scene, model, origins = geometry

    region = survey.build_regions(scene, model, origins, edge_support(*sides))[0]

    assert region["eligible_for_range_comparison"] is False
    assert region["two_adjacent_edges_supported"] is False
    assert region["boundary_supported"] is bool(sides)


def test_rejected_side_does_not_qualify_adjacent_edge_pair(geometry):
    scene, model, origins = geometry
    edges = edge_support("back", "left")
    edges["edges"][1]["accepted"] = False

    region = survey.build_regions(scene, model, origins, edges)[0]

    assert region["eligible_for_range_comparison"] is False
    assert region["accepted_edge_ids"] == ["pad/1/back"]


def test_missing_marker_geometry_cannot_silently_include_printed_regions(geometry):
    scene, model, _ = geometry

    with pytest.raises(ValueError, match="printed-card origin"):
        survey.build_regions(scene, model, {}, edge_support("back", "left"))


def test_no_visible_surface_has_empty_masks_and_no_range_comparison(geometry):
    scene, model, origins = copy.deepcopy(geometry)
    model["translation_mm"][2] = -500

    region = survey.build_regions(scene, model, origins, edge_support("back", "left"))[0]

    assert not region["candidate_surface_mask"].any()
    assert not region["interior_mask"].any()
    assert region["eligible_for_range_comparison"] is False


def test_camera_frame_border_is_not_treated_as_a_safe_pad_interior(geometry):
    scene, model, origins = copy.deepcopy(geometry)
    model["principal_point_px"][0] = 30

    region = survey.build_regions(scene, model, origins, edge_support("back", "left"))[0]

    assert region["candidate_surface_mask"][:, 0].any()
    assert not region["interior_mask"][:, :4].any()


def test_repeated_position_ids_cannot_supply_three_independent_pads():
    pads = [pad_summary(1, 100, 0.1), pad_summary(1, 200, 0.2), pad_summary(2, 300, 0.3)]

    with pytest.raises(ValueError, match="not independent"):
        survey.range_associations(pads)


@pytest.mark.parametrize("distance,noise", [(float("nan"), 0.1), (0, 0.1),
                                           (100, float("inf")), (100, -0.1)])
def test_nonfinite_or_nonphysical_range_metrics_are_rejected(distance, noise):
    with pytest.raises(ValueError):
        survey.range_associations([pad_summary(1, distance, noise)])


def test_overlapping_projected_pads_cannot_double_count_the_same_signal(geometry):
    scene, model, origins = copy.deepcopy(geometry)
    scene["boxes"].append(dict(scene["boxes"][0], location=2))
    origins["2"] = origins["1"]
    supported = edge_support("back", "left")
    supported["edges"] += [dict(item, position=2, id=item["id"].replace("/1/", "/2/"))
                           for item in supported["edges"]]

    regions = survey.build_regions(scene, model, origins, supported)

    assert regions[0]["ambiguous_overlap_pixels_excluded"] > 100
    assert regions[1]["ambiguous_overlap_pixels_excluded"] > 100
    assert not regions[0]["interior_mask"].any()
    assert not regions[1]["interior_mask"].any()
    assert not regions[0]["eligible_for_range_comparison"]
    assert not regions[1]["eligible_for_range_comparison"]


def test_unobserved_long_edge_gap_is_not_filled_with_a_synthetic_line(geometry):
    scene, model, origins = geometry
    supported = edge_support("back", "left")
    supported["edges"][0]["measured_pixels_px"] = [[280, 248], [350, 248]]

    region = survey.build_regions(scene, model, origins, supported)[0]

    assert region["edge_band_mask"][249, 280]
    assert not region["edge_band_mask"][249, 320]


def test_exploratory_xy_translation_moves_roi_and_markers_without_changing_axial_depth(geometry):
    scene, model, origins = geometry
    supported = edge_support("back", "left")

    nominal = survey.build_regions(scene, model, origins, supported)[0]
    shifted = survey.build_regions(scene, model, origins, supported, {1: [10, 0, 0]})[0]

    np.testing.assert_array_equal(shifted["candidate_surface_mask"],
                                  np.roll(nominal["candidate_surface_mask"], 10, axis=1))
    np.testing.assert_array_equal(shifted["marker_mask"], np.roll(nominal["marker_mask"], 10, axis=1))
    assert shifted["model_axial_depth_mm"] == 500
    assert shifted["model_range_mm"] == pytest.approx(np.sqrt(500**2 + 10**2))
    assert shifted["roi_placement"] == "exploratory_xy_translation"
    assert shifted["roi_translation_world_mm"] == [10, 0, 0]
    assert scene["boxes"][0]["lower_mm"] == [-60, -40, -10]


@pytest.mark.parametrize("shifts", [{1: [0, 0, 1]}, {1: [0, 0]},
                                     {1: [float("nan"), 0, 0]}, {2: [1, 0, 0]}])
def test_invalid_or_unknown_roi_translations_are_rejected(geometry, shifts):
    scene, model, origins = geometry

    with pytest.raises(ValueError):
        survey.build_regions(scene, model, origins, edge_support("back", "left"), shifts)


@pytest.fixture
def capture_factory(tmp_path, monkeypatch):
    """Fake only transport decoding/inspection; exercise file hashes and analysis."""
    monkeypatch.setattr(survey, "WIDTH", 8)
    monkeypatch.setattr(survey, "HEIGHT", 8)
    interior = np.zeros((8, 8), bool)
    interior[:, :4] = True
    region = {"position": 1, "model_range_mm": 400,
              "eligible_for_range_comparison": True,
              "roi_placement": "nominal_model", "roi_translation_world_mm": [0, 0, 0],
              "interior_mask": interior, "edge_band_mask": ~interior,
              "marker_mask": np.zeros((8, 8), bool)}
    monkeypatch.setattr(survey, "build_regions", lambda *_: [region])
    monkeypatch.setattr(survey, "inspect_capture", lambda _: {"file_integrity_verified": True})

    def decode(payload):
        planes = np.zeros((9, 8, 8), dtype=np.uint16)
        planes[(payload[0] - ord("A")) % 3::3] = 100
        return planes

    monkeypatch.setattr(survey, "candidate_planes", decode)

    def create(payloads):
        entries = []
        for index, payload in enumerate(payloads):
            filename = f"frame{index}.bin"
            (tmp_path / filename).write_bytes(payload)
            entries.append({"file": filename, "bytes": len(payload),
                            "sha256": hashlib.sha256(payload).hexdigest()})
        manifest = {"capture_kind": "raw_transport", "frames": entries}
        (tmp_path / "manifest.json").write_text(json.dumps(manifest))
        return tmp_path

    return create


def test_duplicate_payloads_never_inflate_temporal_replication(capture_factory):
    capture = capture_factory([b"A", b"B", b"C", b"A", b"A"])

    report = survey.analyze_capture(capture, {}, {}, {}, {})

    assert report["provenance"]["distinct_frames"] == 3
    assert [entry["duplicate"] for entry in report["provenance"]["frames"]] == [False, False, False, True, True]
    assert report["pads"][0]["interior"][0]["qualified_signal_pixels"] == 32
    assert report["pads"][0]["interior"][0]["median_temporal_phase_sd_radians"] > 8
    assert report["sensor_calibrated"] is False
    assert report["metric_depth_available"] is False
    assert report["phase_decode_validated"] is False
    assert report["sensor_accuracy_measured"] is False
    assert report["production_calibration_written"] is False
    assert report["range_associations"][0]["available"] is False
    json.dumps(report, allow_nan=False)


def test_two_distinct_payloads_are_not_enough_despite_many_saved_files(capture_factory):
    capture = capture_factory([b"A", b"B", b"A", b"B"])

    with pytest.raises(ValueError, match="three distinct verified"):
        survey.analyze_capture(capture, {}, {}, {}, {})


def test_no_return_pixels_are_reported_as_missing_signal_without_nan(capture_factory, monkeypatch):
    capture = capture_factory([b"A", b"B", b"C"])
    monkeypatch.setattr(survey, "candidate_planes", lambda _: np.zeros((9, 8, 8), np.uint16))

    report = survey.analyze_capture(capture, {}, {}, {}, {})
    metric = report["pads"][0]["interior"][0]

    assert metric["qualified_signal_pixels"] == 0
    assert metric["qualified_signal_fraction"] == 0
    assert metric["median_temporal_phase_sd_radians"] is None
    assert metric["median_amplitude_arbitrary_units"] is None
    assert metric["zero_code_fraction"] == 1
    json.dumps(report, allow_nan=False)


def test_changed_payload_is_rejected_after_initial_integrity_check(capture_factory):
    capture = capture_factory([b"A", b"B", b"C"])
    (capture / "frame0.bin").write_bytes(b"Z")

    with pytest.raises(ValueError, match="changed after capture verification"):
        survey.analyze_capture(capture, {}, {}, {}, {})


@pytest.mark.parametrize("key", ("manifest_sha256", "scene_sha256", "model_sha256"))
def test_edge_survey_from_different_capture_or_model_is_rejected(capture_factory, key):
    capture = capture_factory([b"A", b"B", b"C"])

    with pytest.raises(ValueError, match="does not match"):
        survey.analyze_capture(capture, {}, {}, {}, {"provenance": {key: "wrong"}})


def test_failed_capture_integrity_prevents_signal_analysis(capture_factory, monkeypatch):
    capture = capture_factory([b"A", b"B", b"C"])
    monkeypatch.setattr(survey, "inspect_capture", lambda _: {"file_integrity_verified": False})

    with pytest.raises(ValueError, match="failed integrity"):
        survey.analyze_capture(capture, {}, {}, {}, {})


def test_accepted_edges_without_capture_and_geometry_provenance_are_rejected(capture_factory):
    capture = capture_factory([b"A", b"B", b"C"])

    with pytest.raises(ValueError, match="provenance"):
        survey.analyze_capture(capture, {}, {}, {}, edge_support("back", "left"))


def test_accepted_edges_with_matching_capture_and_model_provenance_are_usable(capture_factory):
    capture = capture_factory([b"A", b"B", b"C"])
    edges = edge_support("back", "left")
    empty_geometry_hash = hashlib.sha256(b"{}").hexdigest()
    edges["provenance"] = {
        "manifest_sha256": hashlib.sha256((capture / "manifest.json").read_bytes()).hexdigest(),
        "scene_sha256": empty_geometry_hash, "model_sha256": empty_geometry_hash,
    }

    report = survey.analyze_capture(capture, {}, {}, {}, edges)

    assert report["provenance"]["distinct_frames"] == 3
    assert report["metric_depth_available"] is False
    json.dumps(report, allow_nan=False)
