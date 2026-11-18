"""Keep offline deck-reference images separate from verified phase or depth data."""

import base64
import hashlib
import io
import json
import os
import struct
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml
from PIL import Image

from pybravo.deck.teachpoints import Teachpoints
from pybravo.types import Axis
from pybravo.web import vision_scene

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The offline capture reader uses POSIX directory descriptors")


@pytest.fixture(scope="module")
def reference():
    from experimental.femto_macos import deck_reference

    return deck_reference


@pytest.fixture
def profile_data():
    # Deliberately uneven coordinates make axis swaps and defaults visible.
    return {"teachpoints": {
        str(location): {"x": 11.0 + 137.0 * ((location - 1) % 3),
                        "y": 23.0 + 91.0 * ((location - 1) // 3), "z": 40.0 + location}
        for location in range(1, 10)
    }}


@pytest.fixture
def profile_path(tmp_path, profile_data):
    path = tmp_path / "synthetic-profile.yaml"
    path.write_text(yaml.safe_dump(profile_data))
    return path


@pytest.fixture(scope="module")
def valid_payload():
    # Literal layout from the published RawPhaseStreamer preparation. The
    # transport contains extra trailing bytes beyond nine 640x576 codeword views.
    payload = bytearray(6_666_240)
    header = bytearray(160)
    struct.pack_into("<HH", header, 0, 0x5931, 2)
    struct.pack_into("<HH", header, 12, 640, 576)
    struct.pack_into("<H", header, 22, 11)
    struct.pack_into("<H", header, 96, 4)
    struct.pack_into("<H", header, 98, 8 << 6)
    payload[:320:2] = header
    payload[1:320:2] = b"\xa5" * 160
    struct.pack_into("<HH", payload, 320, 0x7C00, 0xFC00)
    struct.pack_into("<H", payload, 320 + 640 * 576 * 2, 0xBEEF)
    payload[6_635_520 - 1152:6_635_520 - 832] = bytes(range(160)) * 2
    payload[6_635_520:6_635_520 + 320] = b"\xff" * 320
    return bytes(payload)


def write_capture(tmp_path, payload):
    directory = tmp_path / "capture"
    directory.mkdir()
    filename = "frame_000000.bin"
    (directory / filename).write_bytes(payload)
    manifest = {
        "schema_version": 1, "data_kind": "RAW_NOT_DEPTH", "capture_kind": "raw_transport",
        "complete": True, "requested_frames": 1, "received_frames": 1,
        "device": {"serial": "SYNTHETIC-ONLY", "vendor_id": 0x2BC5, "product_id": 0x066B, "interface": 2},
        "profile": {"index": 13, "width": 7680, "height": 434, "fps": 5, "sdk_format": 8},
        "frames": [{"file": filename, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                    "metadata_file": None, "metadata_bytes": 0, "metadata_sha256": None,
                    "host_wall_ns": 1700000000000000123}],
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory, manifest


def test_canonical_geometry_matches_existing_scene_with_all_36_named_corners(reference, profile_path, profile_data):
    teachpoints = Teachpoints()
    for location, axes in profile_data["teachpoints"].items():
        for name, axis in zip(("x", "y", "z"), (Axis.X, Axis.Y, Axis.Z), strict=True):
            teachpoints.set_teachpoint(int(location), axis, axes[name])
    bravo = SimpleNamespace(_teachpoints=teachpoints,
                            _deck=SimpleNamespace(get_stack=lambda location: SimpleNamespace(items=[])),
                            profile=SimpleNamespace(head=SimpleNamespace()))
    authority = vision_scene.expected_scene(bravo)

    scene = reference.canonical_deck_scene(profile_path)

    assert scene["frame"] == "machine_xyz_z_up_mm"
    assert scene["boxes"] == authority["boxes"]
    assert scene["points"] == authority["points"]
    assert len(scene["boxes"]) == 9
    assert len({point["id"] for point in scene["points"]}) == 36
    assert scene["points"][0]["world"] == pytest.approx([-6.12, 9.03, -41.0])
    assert scene["profile_sha256"] == hashlib.sha256(profile_path.read_bytes()).hexdigest()
    assert scene["source"] == str(profile_path.resolve())
    assert datetime.fromisoformat(scene["recorded_at"]).tzinfo is not None
    assert scene["capture_time_geometry_confirmed"] is False


def test_geometry_digest_is_stable_and_tracks_changed_teachpoints(reference, profile_path, profile_data):
    first = reference.canonical_deck_scene(profile_path)
    assert reference.canonical_deck_scene(profile_path)["sha256"] == first["sha256"]
    profile_data["teachpoints"]["9"]["z"] += 2.5
    profile_path.write_text(yaml.safe_dump(profile_data))

    changed = reference.canonical_deck_scene(profile_path)

    assert changed["sha256"] != first["sha256"]
    assert changed["profile_sha256"] != first["profile_sha256"]
    assert changed["points"][-1]["world"][2] == first["points"][-1]["world"][2] - 2.5


def test_reference_refuses_ambiguous_string_and_numeric_position_keys(reference, profile_path, profile_data):
    profile_data["teachpoints"][1] = {"x": 999, "y": 999, "z": 999}
    profile_path.write_text(yaml.safe_dump(profile_data))

    with pytest.raises(ValueError, match="exactly one"):
        reference.canonical_deck_scene(profile_path)


@pytest.mark.parametrize("missing", ["all", "location", "axis"])
def test_reference_requires_explicit_teachpoints_without_simulation_defaults(reference, profile_path, profile_data, missing):
    if missing == "all":
        profile_data.pop("teachpoints")
    elif missing == "location":
        profile_data["teachpoints"].pop("9")
    else:
        profile_data["teachpoints"]["5"].pop("z")
    profile_path.write_text(yaml.safe_dump(profile_data))

    with pytest.raises(ValueError):
        reference.canonical_deck_scene(profile_path)


@pytest.mark.parametrize("bad_axis", [None, True, "unknown", float("nan"), float("inf"), -float("inf")])
def test_reference_refuses_invalid_axis_values(reference, profile_path, profile_data, bad_axis):
    profile_data["teachpoints"]["4"]["x"] = bad_axis
    profile_path.write_text(yaml.safe_dump(profile_data))

    with pytest.raises(ValueError):
        reference.canonical_deck_scene(profile_path)


def test_candidate_views_preserve_codewords_and_exact_published_tail_copy(reference, valid_payload):
    original_hash = hashlib.sha256(valid_payload).hexdigest()

    planes = reference.candidate_planes(valid_payload)

    assert planes.shape == (9, 576, 640)
    assert planes.dtype == np.dtype("<u2")
    assert planes[0, 0, :2].tolist() == [0x7C00, 0xFC00]
    assert planes[1, 0, 0] == 0xBEEF
    assert planes.ravel()[-160:].tobytes() == bytes(range(160)) * 2
    assert planes.ravel()[-161] == 0
    assert hashlib.sha256(valid_payload).hexdigest() == original_hash


@pytest.mark.parametrize("payload", [b"", bytes(319), bytes(320)])
def test_candidate_views_refuse_missing_or_short_transport(reference, payload):
    with pytest.raises(ValueError):
        reference.candidate_planes(payload)


@pytest.mark.parametrize("offset,value", [(0, 5931), (2, 3), (12, 639), (14, 575), (22, 10), (96, 5), (98, 7 << 6)])
def test_candidate_views_refuse_unobserved_headers(reference, valid_payload, offset, value):
    payload = bytearray(valid_payload)
    payload[offset * 2:offset * 2 + 4:2] = struct.pack("<H", value)

    with pytest.raises(ValueError):
        reference.candidate_planes(bytes(payload))


@pytest.mark.parametrize("extra", [-1, 1])
def test_candidate_views_require_exact_observed_transport_length(reference, valid_payload, extra):
    payload = valid_payload[:-1] if extra == -1 else valid_payload + b"\x00"
    with pytest.raises(ValueError):
        reference.candidate_planes(payload)


def test_candidate_views_refuse_contiguous_header_even_with_matching_dimensions(reference, valid_payload):
    payload = bytearray(valid_payload)
    payload[:160] = valid_payload[:320:2]
    with pytest.raises(ValueError, match="Unsupported raw layout"):
        reference.candidate_planes(bytes(payload))


def test_rendered_json_cannot_end_its_script_element_and_roundtrips_unicode(reference):
    label = '</script><script>alert("bad")</script>& café\u2028\u2029'
    template = '<script type="application/json">__FEMTO_REVIEW_DATA__</script>'

    html = reference.render_html({"label": label}, template)

    assert html.count("</script>") == 1
    assert "<script>alert" not in html
    encoded = html.removeprefix('<script type="application/json">').removesuffix("</script>")
    assert json.loads(encoded) == {"label": label}
    assert "\\u003c" in encoded and "\\u0026" in encoded


@pytest.mark.parametrize("template", ["no placeholder", "__FEMTO_REVIEW_DATA__ __FEMTO_REVIEW_DATA__"])
def test_rendering_refuses_missing_or_duplicate_data_placeholder(reference, template):
    with pytest.raises(ValueError, match="exactly one"):
        reference.render_html({}, template)


def test_actual_review_template_embeds_one_parseable_data_block(reference):
    template = Path(reference.__file__).with_suffix(".html").read_text()
    payload = {"kind": "femto_deck_reference_review", "label": "</script>& café"}

    html = reference.render_html(payload, template)

    marker = '<script type="application/json" id="review-data">'
    assert html.count(marker) == 1
    encoded = html.split(marker, 1)[1].split("</script>", 1)[0]
    assert json.loads(encoded) == payload
    assert "__FEMTO_REVIEW_DATA__" not in html


@pytest.fixture
def review_template(reference, tmp_path, monkeypatch):
    # Isolate backend tests from UI edits: the template is a boundary dependency.
    source = tmp_path / "template.py"
    source.with_suffix(".html").write_text('<script id="data" type="application/json">__FEMTO_REVIEW_DATA__</script>')
    monkeypatch.setattr(reference, "__file__", str(source))


def embedded_data(page):
    html = page.read_text()
    return json.loads(html.removeprefix('<script id="data" type="application/json">').removesuffix("</script>"))


def test_review_embeds_nine_png_views_and_frozen_reference_without_changing_inputs(
        reference, tmp_path, profile_path, valid_payload, review_template):
    directory, manifest = write_capture(tmp_path, valid_payload)
    original_manifest = (directory / "manifest.json").read_bytes()
    original_profile = profile_path.read_bytes()
    output = tmp_path / "review"

    page = reference.build_review(directory, profile_path, output)

    assert page == output / "index.html"
    data = embedded_data(page)
    assert data["schema_version"] == 1 and data["kind"] == "femto_deck_reference_review"
    assert data["phase_samples_decoded"] is False and data["calibrated_depth_available"] is False
    assert data["capture"]["serial"] == "SYNTHETIC-ONLY"
    assert data["capture"]["host_wall_ns"] == "1700000000000000123"
    assert data["capture"]["frame_sha256"] == manifest["frames"][0]["sha256"]
    assert data["capture"]["manifest_sha256"] == hashlib.sha256(original_manifest).hexdigest()
    assert len(data["views"]) == 9
    assert [view["index"] for view in data["views"]] == list(range(9))
    images = [Image.open(io.BytesIO(base64.b64decode(view["png_data_url"].split(",", 1)[1]))) for view in data["views"]]
    assert {(image.format, image.mode, image.size) for image in images} == {("PNG", "L", (640, 576))}
    assert images[0].getpixel((0, 0)) == 255
    assert images[0].getpixel((2, 0)) == 0
    frozen = json.loads((output / "reference.json").read_text())
    assert frozen == {key: value for key, value in data.items() if key != "views"}
    assert len(frozen["scene"]["points"]) == 36
    assert (directory / "manifest.json").read_bytes() == original_manifest
    assert (directory / "frame_000000.bin").read_bytes() == valid_payload
    assert profile_path.read_bytes() == original_profile
    assert {path.name for path in output.iterdir()} == {".gitignore", "index.html", "reference.json"}
    assert output.stat().st_mode & 0o777 == 0o700


def test_existing_review_is_preserved_instead_of_overwritten(reference, tmp_path, profile_path):
    output = tmp_path / "review"
    output.mkdir()
    page = output / "index.html"
    page.write_text("An existing review must survive")

    with pytest.raises(ValueError, match="already exists"):
        reference.build_review(tmp_path / "missing_capture", profile_path, output)

    assert page.read_text() == "An existing review must survive"
    assert list(output.iterdir()) == [page]


def test_changed_capture_bytes_fail_verification_before_output_is_created(
        reference, tmp_path, profile_path, valid_payload, review_template):
    directory, _ = write_capture(tmp_path, valid_payload)
    tampered = bytearray(valid_payload)
    tampered[400] ^= 1
    (directory / "frame_000000.bin").write_bytes(tampered)
    output = tmp_path / "review"

    with pytest.raises(ValueError, match="verification failed"):
        reference.build_review(directory, profile_path, output)

    assert not output.exists()


@pytest.mark.parametrize("frame_index", [-1, True, 0.5, 1])
def test_invalid_or_missing_frame_index_is_refused(reference, tmp_path, profile_path, valid_payload, frame_index):
    directory, _ = write_capture(tmp_path, valid_payload)
    output = tmp_path / "review"
    with pytest.raises(ValueError):
        reference.build_review(directory, profile_path, output, frame_index)
    assert not output.exists()


@pytest.mark.parametrize("section,key,value", [
    ("device", "vendor_id", 0x1234), ("device", "product_id", 0x9999), ("device", "interface", 0),
    ("device", "serial", " "), ("profile", "width", 640), ("profile", "height", 576),
    ("profile", "sdk_format", 99), (None, "complete", False), (None, "capture_kind", "opaque_nvram_transport"),
])
def test_review_refuses_unverified_camera_or_transport_identity(
        reference, tmp_path, profile_path, valid_payload, section, key, value):
    directory, manifest = write_capture(tmp_path, valid_payload)
    target = manifest if section is None else manifest[section]
    target[key] = value
    (directory / "manifest.json").write_text(json.dumps(manifest))
    output = tmp_path / "review"

    with pytest.raises(ValueError):
        reference.build_review(directory, profile_path, output)

    assert not output.exists()
