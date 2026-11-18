"""Automatic alignment must earn independent frame and whole-marker evidence."""

import base64
import hashlib
import json
import os
import struct
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
import yaml

from experimental.femto_macos import auto_deck_alignment as alignment
from experimental.femto_macos import deck_reference
from pybravo.profile.profile import BravoProfile
from pybravo.vision import deck_cards
from pybravo.web.vision_scene import card_origins

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The offline capture reader uses POSIX directory descriptors")

QUAD = np.array([[100.0, 100.0], [130.0, 100.0], [130.0, 130.0], [100.0, 130.0]])
KNOWN_H = np.array([[1.2, 0.13, 50.0], [-0.07, 1.05, 80.0], [0.0003, -0.0001, 1.0]])
ORIGINS = {1: [0.0, 0.0, -50.0], 2: [150.0, 0.0, -50.0], 5: [150.0, 100.0, -50.0]}


def observation(frame, *, marker_id=1, corners=QUAD, variant="raw11_linear", slice_index=0, **extra):
    decoded = deck_cards.decode_marker_id(marker_id)
    position, role = decoded if decoded else (None, "unknown")
    return {"frame_index": frame, "id": marker_id, "position": position, "role": role,
            "corners": np.asarray(corners).tolist(), "variant": variant, "slice": slice_index, **extra}


def project_known(world, matrix=KNOWN_H, radial=0.0):
    homogeneous = np.column_stack((world, np.ones(len(world)))) @ matrix.T
    pixels = homogeneous[:, :2] / homogeneous[:, 2, None]
    delta = (pixels - [320.0, 288.0]) / 320.0
    return pixels + 320.0 * radial * np.sum(delta ** 2, axis=1, keepdims=True) * delta


def synthetic_markers(*, origins=ORIGINS, matrix=KNOWN_H, radial=0.0, ids=(1, 2, 5)):
    result = []
    for marker_id in ids:
        position, role = deck_cards.decode_marker_id(marker_id)
        layout = deck_cards.card_layout(position)
        printed = next(marker for marker in layout["markers"] if marker["id"] == marker_id)
        world = np.asarray(deck_cards.marker_corners_mm(printed)) + np.asarray(origins[position][:2])
        result.append({"id": marker_id, "position": position, "role": role, "accepted": True,
                       "corners_px": project_known(world, matrix, radial).tolist(), "fit_error_px": None})
    return result


def test_multiple_slices_and_contrasts_in_one_frame_do_not_supply_independent_votes():
    readings = [observation(0, variant=variant, slice_index=slice_index)
                for variant in ("raw11_linear", "low10_linear") for slice_index in range(9)]

    marker, = alignment.aggregate_markers(readings, 3)

    assert marker["observations"] == 18
    assert marker["frames_used"] == 1 and marker["frame_indices"] == [0]
    assert marker["required_frames"] == 3 and marker["accepted"] is False


@pytest.mark.parametrize("verified,seen,accepted", [(3, 3, True), (8, 3, False), (8, 4, True)])
def test_temporal_recurrence_includes_verified_frames_with_no_detection(verified, seen, accepted):
    marker, = alignment.aggregate_markers([observation(frame) for frame in range(seen)], verified)

    assert marker["accepted"] is accepted
    assert marker["frames_used"] == seen
    assert marker["jitter_px"] == 0


def test_conflicting_same_frame_detections_drop_that_frame_entirely():
    readings = [observation(frame) for frame in range(3)]
    readings += [observation(3), observation(3, corners=QUAD + [12, 0], variant="low10_linear")]

    marker, = alignment.aggregate_markers(readings, 4)

    assert marker["accepted"] is True
    assert marker["frame_indices"] == [0, 1, 2]
    assert marker["rejected_frames"][0]["frame_index"] == 3
    assert "Conflicting" in marker["rejected_frames"][0]["reason"]
    assert marker["corners_px"] == QUAD.tolist()


def test_duplicate_marker_in_one_detector_view_is_ambiguous_even_at_same_corners():
    readings = [observation(frame) for frame in range(3)] + [observation(2)]

    marker, = alignment.aggregate_markers(readings, 3)

    assert marker["accepted"] is False
    assert marker["frame_indices"] == [0, 1]
    assert "Duplicate marker ID" in marker["rejected_frames"][0]["reason"]


@pytest.mark.parametrize("marker_id", [0, 16, 17])
def test_unknown_and_standing_markers_cannot_become_planar_correspondences(marker_id):
    marker, = alignment.aggregate_markers([observation(frame, marker_id=marker_id) for frame in range(3)], 3)

    assert marker["frames_used"] == 3
    assert marker["accepted"] is False
    assert marker["reasons"]


def test_detector_identity_must_match_the_shared_printed_card_layout():
    readings = [observation(frame) for frame in range(3)]
    readings[1]["position"] = 2
    marker, = alignment.aggregate_markers(readings, 3)
    assert marker["accepted"] is False
    assert any("canonical printed layout" in reason for reason in marker["reasons"])


def test_temporally_moving_marker_is_not_stabilized_by_its_median():
    readings = [observation(0), observation(1), observation(2, corners=QUAD + [7, 0])]
    marker, = alignment.aggregate_markers(readings, 3)
    assert marker["accepted"] is False
    assert marker["jitter_px"] == pytest.approx(7)


def test_nonfinite_corner_observation_is_excluded_from_temporal_evidence():
    malformed = QUAD.copy()
    malformed[1, 0] = np.nan
    readings = [observation(0), observation(1), observation(2, corners=malformed)]

    marker, = alignment.aggregate_markers(readings, 3)

    assert marker["accepted"] is False
    assert marker["frame_indices"] == [0, 1]
    assert "finite XY" in marker["rejected_frames"][0]["reason"]


def test_three_visible_cards_are_sufficient_without_fabricating_full_deck_coverage():
    result = alignment.fit_alignment(synthetic_markers(), ORIGINS)

    assert result["validation"]["passed"] is True
    assert result["validation"]["independent_physical_validation"] is False
    assert result["fit"]["rms_px"] < 1e-3
    assert len(result["points"]) == 12
    assert {point["card"] for point in result["points"]} == {1, 2, 5}
    assert {card["position"] for card in result["card_outlines"]} == {1, 2, 5}
    assert all(card["measured"] is False for card in result["card_outlines"])
    assert all(card["may_extend_beyond_measured_support"] is True for card in result["card_outlines"])
    assert "extrapolation" in result["support"]["meaning"]


def test_too_few_accepted_markers_do_not_fit_even_with_rejected_marker_present():
    markers = synthetic_markers()
    markers[2]["accepted"] = False

    result = alignment.fit_alignment(markers, ORIGINS)

    assert result["homography"] is None
    assert result["validation"]["passed"] is False
    assert result["points"] == []


def test_collinear_image_evidence_has_no_planar_fit():
    markers = synthetic_markers()
    for marker in markers:
        corners = np.asarray(marker["corners_px"])
        corners[:, 1] = 20
        marker["corners_px"] = corners.tolist()

    result = alignment.fit_alignment(markers, ORIGINS)

    assert result["homography"] is None
    assert result["validation"]["passed"] is False


def test_validation_refits_with_all_four_corners_of_one_marker_withheld(monkeypatch):
    calls = []
    original_fit = alignment._fit_model

    def recorded_fit(world, pixels, radial):
        calls.append((world.copy(), radial))
        return original_fit(world, pixels, radial)

    monkeypatch.setattr(alignment, "_fit_model", recorded_fit)
    result = alignment.fit_alignment(synthetic_markers(), ORIGINS)
    full = np.asarray([point["world"][:2] for point in result["points"]])
    heldout_worlds = [world for world, radial in calls if not radial and len(world) < len(full)]

    assert len(heldout_worlds) == 3
    assert {item["marker"] for item in result["validation"]["results"]} == {1, 2, 5}
    expected = {frozenset(map(tuple, np.delete(full, np.s_[start:start + 4], axis=0))) for start in (0, 4, 8)}
    assert {frozenset(map(tuple, world)) for world in heldout_worlds} == expected
    assert {len(world) for world in heldout_worlds} == {8}


def test_known_smooth_radial_mapping_is_recovered_with_fixed_bounds():
    result = alignment.fit_alignment(synthetic_markers(radial=0.18), ORIGINS)

    assert result["model"]["name"] == "homography_plus_one_radial"
    assert result["model"]["k"] == pytest.approx(0.18, abs=1e-5)
    assert result["model"]["k_bounds"] == [-0.15, 0.4]
    assert result["model"]["center"] == [320.0, 288.0]
    assert result["model"]["scale"] == 320.0
    assert result["fit"]["rms_px"] < 1e-5
    assert result["validation"]["passed"] is True
    assert result["baseline"]["fit"]["rms_px"] > result["fit"]["rms_px"]
    assert {card["position"] for card in result["projected_cards"]} == {1, 2, 5}
    assert all(len(card["pixels"]) == 69 for card in result["projected_cards"])
    np.testing.assert_allclose([card["pixels"][0] for card in result["projected_cards"]],
                               [card["pixels"][-1] for card in result["projected_cards"]], atol=1e-10)


def test_radial_fit_never_expands_bounds_to_match_an_out_of_range_distortion():
    result = alignment.fit_alignment(synthetic_markers(radial=0.7), ORIGINS)

    assert result["radial_candidate"] is not None
    model = result["radial_candidate"]["model"]
    assert -0.15 <= model["k"] <= 0.4
    assert model["k_at_bound"] is True
    assert model["k_bounds"] == [-0.15, 0.4]
    assert result["validation"]["thresholds"] == {
        "training_rms_px": 3.0, "held_out_rms_px": 3.0, "held_out_max_px": 6.0,
    }


def test_consistently_mirrored_camera_coordinates_still_fit_a_planar_image_map():
    reflection = np.array([[-1.0, 0, 639.0], [0, 1.0, 0], [0, 0, 1.0]])
    result = alignment.fit_alignment(synthetic_markers(matrix=reflection @ KNOWN_H), ORIGINS)

    assert result["validation"]["passed"] is True
    assert result["fit"]["rms_px"] < 1e-3
    assert result["validation"]["independent_physical_validation"] is False


def test_one_reversed_corner_order_cannot_pass_held_out_alignment():
    markers = synthetic_markers()
    markers[1]["corners_px"] = np.asarray(markers[1]["corners_px"])[[1, 0, 3, 2]].tolist()

    result = alignment.fit_alignment(markers, ORIGINS)

    assert result["validation"]["passed"] is False
    assert any(not check["passed"] for check in result["validation"]["results"])


@pytest.fixture
def synthetic_profile(tmp_path):
    data = {"teachpoints": {
        str(position): {"x": 14.38 + 145.0 * ((position - 1) % 3),
                        "y": 11.24 + 95.0 * ((position - 1) // 3), "z": 50.0}
        for position in range(1, 10)
    }}
    path = tmp_path / "synthetic-profile.yaml"
    path.write_text(yaml.safe_dump(data))
    profile = BravoProfile._from_dict(data)
    model = SimpleNamespace(profile=profile, _teachpoints=profile.teachpoints, _deck=None)
    origin_description = card_origins(model, thickness_mm=0.0)
    return path, origin_description


def raw_payload(counter):
    payload = bytearray(6_666_240)
    header = bytearray(160)
    struct.pack_into("<HH", header, 0, 0x5931, 2)
    struct.pack_into("<H", header, 8, counter)
    struct.pack_into("<HH", header, 12, 640, 576)
    struct.pack_into("<H", header, 22, 11)
    struct.pack_into("<H", header, 96, 4)
    struct.pack_into("<H", header, 98, 8 << 6)
    payload[:320:2] = header
    payload[1:320:2] = b"\xa5" * 160
    return payload


def saved_capture(tmp_path, counters):
    directory = tmp_path / "capture"
    directory.mkdir()
    frames = []
    for index, counter in enumerate(counters):
        payload = raw_payload(counter)
        filename = f"frame_{index:06d}.bin"
        (directory / filename).write_bytes(payload)
        frames.append({"file": filename, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                       "metadata_file": None, "metadata_bytes": 0, "metadata_sha256": None})
    manifest = {"schema_version": 1, "data_kind": "RAW_NOT_DEPTH", "capture_kind": "raw_transport",
                "complete": True, "requested_frames": len(frames), "received_frames": len(frames),
                "device": {"serial": "SYNTHETIC-ONLY", "vendor_id": 0x2BC5, "product_id": 0x066B, "interface": 2},
                "profile": {"index": 13, "width": 7680, "height": 434, "fps": 5, "sdk_format": 8},
                "frames": frames}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory, manifest


def synthetic_detector(monkeypatch, origin_description):
    origins = {int(position): values for position, values in origin_description["cards"].items()}
    markers = [{"id": item["id"], "position": item["position"], "role": item["role"],
                "corners": item["corners_px"]} for item in synthetic_markers(origins=origins)]
    calls = []

    def detect(grey):
        assert grey.shape == (576, 640) and grey.dtype == np.uint8
        calls.append(None)
        return {"markers": markers, "mirrored": False}

    monkeypatch.setattr(alignment, "read_markers", detect)
    return calls


def test_capture_analysis_uses_canonical_geometry_and_keeps_depth_and_write_claims_false(
        tmp_path, synthetic_profile, monkeypatch):
    profile_path, origin_description = synthetic_profile
    directory, manifest = saved_capture(tmp_path, [1, 2, 3])
    original_manifest = (directory / "manifest.json").read_bytes()
    original_profile = profile_path.read_bytes()
    calls = synthetic_detector(monkeypatch, origin_description)
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}

    report = alignment.analyze_capture(directory, profile_path)

    assert report["status"] == "estimated" and report["local_validation_passed"] is True
    assert report["kind"] == "experimental_femto_planar_card_alignment"
    assert {marker["position"] for marker in report["markers"] if marker["accepted"]} == {1, 2, 5}
    assert len(calls) == 3 * 9 * 2
    assert report["provenance"]["card_origins"] == origin_description
    assert report["provenance"]["profile_sha256"] == hashlib.sha256(original_profile).hexdigest()
    assert report["provenance"]["manifest_sha256"] == hashlib.sha256(original_manifest).hexdigest()
    layouts = [deck_cards.card_layout(position) for position in deck_cards.POSITIONS]
    canonical = json.dumps(layouts, sort_keys=True, separators=(",", ":"), allow_nan=False)
    assert report["provenance"]["card_layout_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert report["provenance"]["card_layout_source"] == "pybravo.vision.deck_cards"
    assert report["provenance"]["distinct_verified_frames"] == 3
    assert report["provenance"]["analyzed_frames"] == 3
    assert report["points"][0]["world"] == pytest.approx([45.88, 24.74, -50.0])
    assert report["depth_available"] is False
    assert report["calibrated_depth_available"] is False
    assert report["phase_samples_decoded"] is False
    assert report["payload_structure_validated"] is False
    assert report["production_calibration_written"] is False
    assert report["validation"]["independent_physical_validation"] is False
    assert "3D" in " ".join(report["provenance"]["assumptions"])
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == before
    assert profile_path.read_bytes() == original_profile
    assert (directory / "manifest.json").read_bytes() == original_manifest
    assert [hashlib.sha256((directory / frame["file"]).read_bytes()).hexdigest() for frame in manifest["frames"]] == [
        frame["sha256"] for frame in manifest["frames"]]
    json.dumps(report, allow_nan=False)


def test_identical_payloads_with_separate_files_are_one_independent_frame(
        tmp_path, synthetic_profile, monkeypatch):
    profile_path, origin_description = synthetic_profile
    directory, _ = saved_capture(tmp_path, [1, 1, 1])
    calls = synthetic_detector(monkeypatch, origin_description)

    report = alignment.analyze_capture(directory, profile_path)

    assert report["status"] == "insufficient_evidence"
    assert report["homography"] is None
    assert report["local_validation_passed"] is False
    assert report["provenance"]["verified_frames"] == 3
    assert report["provenance"]["distinct_verified_frames"] == 1
    assert report["provenance"]["analyzed_frames"] == 1
    assert [frame["repeated_payload"] for frame in report["provenance"]["frames"]] == [False, True, True]
    assert len(calls) == 18
    assert all(marker["frames_used"] == 1 and not marker["accepted"] for marker in report["markers"])


def test_capture_hash_failure_prevents_any_detection(tmp_path, synthetic_profile, monkeypatch):
    profile_path, origin_description = synthetic_profile
    directory, _ = saved_capture(tmp_path, [1])
    payload = raw_payload(2)
    (directory / "frame_000000.bin").write_bytes(payload)
    calls = synthetic_detector(monkeypatch, origin_description)

    with pytest.raises(ValueError, match="verification failed"):
        alignment.analyze_capture(directory, profile_path)

    assert calls == []


def test_automatic_review_embeds_alignment_report_and_same_grid_contrast_view(
        tmp_path, synthetic_profile, monkeypatch):
    profile_path, origin_description = synthetic_profile
    directory, _ = saved_capture(tmp_path, [1, 2, 3])
    synthetic_detector(monkeypatch, origin_description)
    output = tmp_path / "review"

    page = deck_reference.build_review(directory, profile_path, output, automatic=True)

    data_text = page.read_text().split('<script type="application/json" id="review-data">', 1)[1].split("</script>", 1)[0]
    data = json.loads(data_text)
    report = json.loads((output / "automatic_alignment.json").read_text())
    frozen = json.loads((output / "reference.json").read_text())
    assert data["automatic_alignment"] == report == frozen["automatic_alignment"]
    assert report["status"] == "estimated"
    assert report["provenance"]["manifest_sha256"] == data["capture"]["manifest_sha256"]
    assert report["provenance"]["profile_sha256"] == data["scene"]["profile_sha256"]
    assert report["provenance"]["scene_sha256"] == data["scene"]["sha256"]
    assert len(data["views"]) == 10
    contrast = data["views"][-1]
    assert contrast["index"] == 9 and contrast["label"] == "Printed-label contrast"
    png = base64.b64decode(contrast["png_data_url"].split(",", 1)[1])
    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    assert image.shape == (576, 640) and image.dtype == np.uint8
    assert "contrast only" in contrast["mapping"]
    assert data["phase_samples_decoded"] is False
    assert data["calibrated_depth_available"] is False
    assert "views" not in frozen
    assert {path.name for path in output.iterdir()} == {
        ".gitignore", "index.html", "reference.json", "automatic_alignment.json",
    }


@pytest.mark.parametrize("changed_hash", ["manifest_sha256", "profile_sha256", "scene_sha256"])
def test_automatic_review_rejects_mismatched_analysis_provenance_before_writing(
        tmp_path, synthetic_profile, monkeypatch, changed_hash):
    profile_path, _ = synthetic_profile
    directory, _ = saved_capture(tmp_path, [1])
    scene = deck_reference.canonical_deck_scene(profile_path)
    provenance = {"manifest_sha256": hashlib.sha256((directory / "manifest.json").read_bytes()).hexdigest(),
                  "profile_sha256": scene["profile_sha256"], "scene_sha256": scene["sha256"]}
    provenance[changed_hash] = "0" * 64
    monkeypatch.setattr(alignment, "analyze_capture", lambda *_: {"provenance": provenance})
    output = tmp_path / "review"

    with pytest.raises(ValueError, match="changed during automatic alignment"):
        deck_reference.build_review(directory, profile_path, output, automatic=True)

    assert not output.exists()


def test_metric_review_requires_automatic_alignment_before_accessing_a_capture(tmp_path):
    with pytest.raises(ValueError, match="require automatic"):
        deck_reference.build_review(tmp_path / "missing", tmp_path / "missing.yaml",
                                    tmp_path / "review", metric_reference=True)
    assert not (tmp_path / "review").exists()


def test_metric_review_embeds_and_exports_provisional_report(tmp_path, synthetic_profile, monkeypatch):
    from experimental.femto_macos import metric_reference

    profile_path, origin_description = synthetic_profile
    directory, _ = saved_capture(tmp_path, [1, 2, 3])
    synthetic_detector(monkeypatch, origin_description)
    output = tmp_path / "metric-review"
    received = []

    def reference(alignment_report):
        received.append(alignment_report)
        return {"kind": "experimental_femto_metric_reference", "status": "provisional_reference",
                "sensor_calibrated": False, "sensor_depth_measured": False,
                "production_calibration_written": False,
                "references": [{"marker": 1, "position": 1, "range_mm": 300.0,
                                "range_min_mm": 290.0, "range_max_mm": 310.0,
                                "is_confidence_interval": False}], "messages": [],
                "provenance": alignment_report["provenance"]}

    monkeypatch.setattr(metric_reference, "analyze_alignment", reference)

    page = deck_reference.build_review(directory, profile_path, output, automatic=True, metric_reference=True)

    data = json.loads(page.read_text().split('<script type="application/json" id="review-data">', 1)[1].split("</script>", 1)[0])
    exported = json.loads((output / "metric_reference.json").read_text())
    assert len(received) == 1
    assert received[0] == data["automatic_alignment"]
    assert exported == data["metric_reference"]
    assert exported == json.loads((output / "reference.json").read_text())["metric_reference"]
    assert exported["provenance"] == data["automatic_alignment"]["provenance"]
    assert exported["sensor_calibrated"] is False and exported["sensor_depth_measured"] is False
    assert data["calibrated_depth_available"] is False


def test_metric_failure_retains_image_alignment_and_records_unavailable_references(
        tmp_path, synthetic_profile, monkeypatch):
    from experimental.femto_macos import metric_reference

    profile_path, origin_description = synthetic_profile
    directory, _ = saved_capture(tmp_path, [1, 2, 3])
    synthetic_detector(monkeypatch, origin_description)
    output = tmp_path / "metric-review"

    def unavailable(_):
        raise ValueError("No usable camera geometry")

    monkeypatch.setattr(metric_reference, "analyze_alignment", unavailable)

    page = deck_reference.build_review(directory, profile_path, output, automatic=True, metric_reference=True)

    data = json.loads(page.read_text().split('<script type="application/json" id="review-data">', 1)[1].split("</script>", 1)[0])
    assert data["automatic_alignment"]["status"] == "estimated"
    report = data["metric_reference"]
    assert report["status"] == "insufficient_evidence"
    assert report["references"] == []
    assert report["messages"] == ["Distance references unavailable: No usable camera geometry"]
    assert report["sensor_calibrated"] is False
    assert report["sensor_depth_measured"] is False
    assert report["production_calibration_written"] is False
    assert report == json.loads((output / "metric_reference.json").read_text())
