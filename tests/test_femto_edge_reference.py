"""Screenshot registration transfers annotations, not assumed model corners."""

import hashlib
import json

import cv2
import numpy as np
import pytest
from PIL import Image

from experimental.femto_macos import edge_reference as reference
from tests.test_femto_deck_reference import valid_payload as valid_payload
from tests.test_femto_deck_reference import write_capture


def texture(seed=31):
    rng = np.random.default_rng(seed)
    noise = rng.integers(0, 256, size=(576, 640), dtype=np.uint8)
    return cv2.GaussianBlur(noise, (3, 3), 0.8)


def annotated_rgb(gray):
    rgb = cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
    cv2.line(rgb, (90, 85), (430, 115), (255, 165, 0), 5)
    cv2.line(rgb, (60, 290), (550, 355), (255, 165, 0), 5)
    cv2.line(rgb, (600, 210), (550, 355), (255, 48, 0), 5)
    return rgb


@pytest.fixture(scope="module")
def matched_images():
    native = texture()
    screenshot = annotated_rgb(cv2.resize(native[180:550, 20:620], (900, 555)))
    expected = np.array([[2 / 3, 0, 20 - 1 / 6], [0, 2 / 3, 180 - 1 / 6]])
    return native, screenshot, expected


def test_extracts_three_strokes_with_stable_color_order_and_endpoint_direction(matched_images):
    _, screenshot, _ = matched_images

    lines = reference.extract_annotation_lines(screenshot)

    assert [line["id"] for line in lines] == ["orange_1", "orange_2", "red_1"]
    assert [line["color"] for line in lines] == ["orange", "orange", "red"]
    assert np.asarray(lines[0]["screenshot_endpoints_px"]) == pytest.approx(np.array([[90, 85], [430, 115]]), abs=4)
    assert np.asarray(lines[1]["screenshot_endpoints_px"]) == pytest.approx(np.array([[60, 290], [550, 355]]), abs=4)
    assert np.asarray(lines[2]["screenshot_endpoints_px"]) == pytest.approx(np.array([[600, 210], [550, 355]]), abs=4)
    assert {line["observation_kind"] for line in lines} == {"user_drawn_stroke"}


def test_colored_spots_and_thick_blocks_are_not_reported_as_long_edge_strokes():
    rgb = np.full((160, 220, 3), 80, np.uint8)
    cv2.circle(rgb, (30, 30), 3, (255, 165, 0), -1)
    cv2.rectangle(rgb, (70, 20), (130, 80), (255, 48, 0), -1)

    assert reference.extract_annotation_lines(rgb) == []


def test_crop_and_resize_registration_recovers_native_pixel_transform(matched_images):
    native, screenshot, expected = matched_images

    result = reference.register_images(screenshot, native)

    assert result["accepted"] is True
    assert result["inliers"] >= 100
    assert result["rms_px"] < 0.5
    assert result["screenshot_hull_fraction"] > 0.5
    assert np.asarray(result["transform"]) == pytest.approx(expected, abs=0.3)
    assert result["scale_native_per_screenshot_pixel"] == pytest.approx(2 / 3, abs=0.001)


def test_nonmatching_textured_images_cannot_supply_an_accepted_transform(matched_images):
    _, screenshot, _ = matched_images

    result = reference.register_images(screenshot, texture(seed=812))

    assert result["accepted"] is False
    assert result["messages"]


def test_annotation_strokes_alone_cannot_register_a_featureless_image():
    screenshot = annotated_rgb(np.full((555, 900), 80, np.uint8))

    result = reference.register_images(screenshot, texture())

    assert result["accepted"] is False
    assert result["transform"] is None
    assert result["inliers"] == 0


def test_small_shared_patch_is_rejected_when_features_do_not_cover_the_screenshot():
    native = texture()
    screenshot = np.full((576, 640), 80, np.uint8)
    screenshot[200:340, 200:340] = native[200:340, 200:340]

    result = reference.register_images(cv2.cvtColor(screenshot, cv2.COLOR_GRAY2RGB), native)

    assert result["inliers"] >= 30
    assert result["screenshot_hull_fraction"] < 0.1
    assert result["accepted"] is False
    assert any("too little" in message for message in result["messages"])


def test_point_transfer_applies_translation_after_the_full_affine_linear_part():
    transform = np.array([[0.5, -0.25, 13], [0.25, 0.5, -7]])

    found = reference.transform_points([[4, 8], [-2, 6]], transform)

    assert found == pytest.approx(np.array([[13, -2], [10.5, -4.5]]))


@pytest.mark.parametrize("points,transform", [
    ([[0, np.nan]], [[1, 0, 0], [0, 1, 0]]),
    ([[0, 1]], [[1, 0, np.inf], [0, 1, 0]]),
    ([0, 1], [[1, 0, 0], [0, 1, 0]]),
    ([[0, 1]], [[1, 0], [0, 1]]),
])
def test_invalid_point_transfer_is_refused(points, transform):
    with pytest.raises(ValueError):
        reference.transform_points(points, transform)


@pytest.mark.parametrize("image", [
    np.zeros((40, 50), np.uint8),
    np.zeros((40, 50, 4), np.uint8),
    np.zeros((40, 50, 3), float),
    np.zeros((10, 50, 3), np.uint8),
])
def test_annotation_input_requires_bounded_unsigned_byte_rgb(image):
    with pytest.raises(ValueError, match="Screenshot"):
        reference.extract_annotation_lines(image)


def synthetic_capture(tmp_path, payload, native):
    data = bytearray(payload)
    codes = np.rint(native.astype(float) * 2047 / 255).astype("<u2").tobytes()
    data[320:320 + len(codes)] = codes
    return write_capture(tmp_path, bytes(data))


def test_verified_capture_transfers_strokes_without_using_model_geometry(tmp_path, valid_payload, matched_images):
    native, screenshot, expected = matched_images
    capture, manifest = synthetic_capture(tmp_path, valid_payload, native)
    source = tmp_path / "annotated.png"
    Image.fromarray(screenshot).save(source)

    report = reference.analyze_capture(source, capture)

    assert report["status"] == "registered_annotations"
    assert report["file_integrity_verified"] is True
    assert report["geometry_used_for_registration"] is False
    assert report["depth_sensor_calibrated"] is False
    assert report["production_calibration_written"] is False
    assert report["registration"]["frame_sha256"] == manifest["frames"][0]["sha256"]
    assert report["registration"]["slice_index"] == 0
    assert report["provenance"]["screenshot_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    transferred = report["lines"][0]
    expected_pixels = np.array([[90, 85], [430, 115]]) @ expected[:, :2].T + expected[:, 2]
    assert np.asarray(transferred["pixel_endpoints_px"]) == pytest.approx(expected_pixels, abs=3)
    assert transferred["physical_endpoint_accuracy_established"] is False
    assert transferred["inside_native_image"] is True
    assert json.loads(json.dumps(report, allow_nan=False))["depth_sensor_calibrated"] is False


def test_tampered_raw_bytes_are_refused_before_annotations_can_be_transferred(tmp_path, valid_payload, matched_images):
    native, screenshot, _ = matched_images
    capture, manifest = synthetic_capture(tmp_path, valid_payload, native)
    source = tmp_path / "annotated.png"
    Image.fromarray(screenshot).save(source)
    (capture / manifest["frames"][0]["file"]).write_bytes(b"damaged")

    with pytest.raises(ValueError, match="Capture verification failed"):
        reference.analyze_capture(source, capture)


def test_capture_with_no_corresponding_image_retains_strokes_without_native_coordinates(tmp_path, valid_payload, matched_images):
    _, screenshot, _ = matched_images
    capture, _ = synthetic_capture(tmp_path, valid_payload, texture(seed=812))
    source = tmp_path / "unmatched.png"
    Image.fromarray(screenshot).save(source)

    report = reference.analyze_capture(source, capture)

    assert report["status"] == "unmatched_screenshot"
    assert report["registration"] is None
    assert report["accepted_candidate_count"] == 0
    assert len(report["lines"]) == 3
    assert all("pixel_endpoints_px" not in line for line in report["lines"])
    assert report["depth_sensor_calibrated"] is False


def test_registered_stroke_outside_native_frame_retains_reason_without_coordinates(tmp_path, valid_payload):
    native = texture()
    screenshot_gray = np.full((576, 900), 80, np.uint8)
    screenshot_gray[:, :640] = native
    screenshot = annotated_rgb(screenshot_gray)
    cv2.line(screenshot, (700, 300), (850, 400), (255, 48, 0), 5)
    capture, _ = synthetic_capture(tmp_path, valid_payload, native)
    source = tmp_path / "outside.png"
    Image.fromarray(screenshot).save(source)

    report = reference.analyze_capture(source, capture)

    assert report["status"] == "registered_annotations"
    outside = next(line for line in report["lines"] if line["id"] == "red_2")
    assert outside["inside_native_image"] is False
    assert "pixel_endpoints_px" not in outside
    assert "outside" in outside["reason"]
    assert outside["physical_endpoint_accuracy_established"] is False
