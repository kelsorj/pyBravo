"""Inspect synthetic raw-camera evidence without an SDK, device, or depth engine."""

import hashlib
import importlib.util
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

INSPECTOR_PATH = Path(__file__).resolve().parents[1] / "experimental" / "femto_macos" / "inspect_capture.py"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="The offline capture reader uses POSIX directory descriptors")


@pytest.fixture(scope="module")
def inspector():
    spec = importlib.util.spec_from_file_location("_femto_inspector_under_test", INSPECTOR_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def nvram_frame(blob=b"opaque calibration bytes", *, counter=11, timestamp=123456, extension=0, trailing=b""):
    # Publicly documented packed transport header: counter, extension length,
    # device timestamp, two dimensions, blob length. The blob stays opaque.
    return struct.pack("<QHQHHI", counter, extension, timestamp, 1024, 512, len(blob)) + blob + trailing


def mipi_frame(*, encoding="contiguous", counter=42):
    header = bytearray(160)
    struct.pack_into("<HH", header, 0, 0x5931, 2)
    struct.pack_into("<HHHH", header, 8, counter, 0, 16, 8)
    struct.pack_into("<H", header, 96, 4)
    struct.pack_into("<H", header, 98, 5 | (2 << 6) | (3 << 12))
    struct.pack_into("<H", header, 100, 1 | (4 << 4) | (2 << 8))
    struct.pack_into("<H", header, 104, 7 | (9 << 9))
    struct.pack_into("<H", header, 106, 8000)
    struct.pack_into("<HH", header, 110, 75, 13)
    if encoding == "stride2":
        padded = bytearray([0xA5] * 320)
        padded[::2] = header
        return bytes(padded) + b"uninterpreted sample bytes"
    return bytes(header) + b"uninterpreted sample bytes"


def make_capture(tmp_path, payloads, *, kind="opaque_nvram_transport", metadata=None):
    directory = tmp_path / "capture"
    directory.mkdir()
    frames = []
    for index, payload in enumerate(payloads):
        filename = f"frame_{index:06d}.bin"
        (directory / filename).write_bytes(payload)
        metadata_payload = None if metadata is None else metadata[index]
        metadata_filename = None if not metadata_payload else f"frame_{index:06d}.metadata.bin"
        if metadata_filename:
            (directory / metadata_filename).write_bytes(metadata_payload)
        frames.append(
            {
                "file": filename,
                "bytes": len(payload),
                "sha256": digest(payload),
                "metadata_file": metadata_filename,
                "metadata_sha256": None if not metadata_payload else digest(metadata_payload),
                "metadata_bytes": 0 if not metadata_payload else len(metadata_payload),
                "sdk_sequence": index + 1,
                "sdk_timestamp_raw": index * 200000,
                "sdk_system_timestamp_us": 1000000 + index * 200000,
                "host_wall_ns": 2000000000 + index * 200000000,
                "host_steady_ns": 3000000000 + index * 200000000,
            }
        )
    manifest = {
        "schema_version": 1,
        "data_kind": "RAW_NOT_DEPTH",
        "depth_engine_used": False,
        "calibrated_depth_available": False,
        "payload_structure_validated": False,
        "calibration_blob_decoded": False,
        "sdk_revision": "575347ca742d219ef61b1e214e97043f17f48d23",
        "transport_patch": "macos-bolt-raw-enumeration-v1",
        "capture_kind": kind,
        "complete": True,
        "reason": "",
        "requested_frames": len(frames),
        "received_frames": len(frames),
        "timeout_seconds": 10,
        "device": {"serial": "SYNTHETIC-ONLY", "vid": 0x2BC5, "pid": 0x066B, "interface_index": 2},
        "profile": {"index": 13, "width": 1024, "height": 512, "fps": 5, "sdk_format": 8},
        "frames": frames,
    }
    write_manifest(directory, manifest)
    return directory, manifest


def write_manifest(directory, manifest):
    (directory / "manifest.json").write_text(json.dumps(manifest))


def assert_no_depth_claim(report):
    assert report["calibrated_depth_available"] is False
    assert report["calibration_blob_decoded"] is False
    assert report["payload_structure_validated"] is False


def test_nvram_parser_extracts_exact_opaque_blob_hash_without_counting_trailing_bytes(inspector):
    blob = b"\x00\xffopaque\x80\x01"
    result = inspector.parse_nvram_header(nvram_frame(blob, counter=17, timestamp=987654, trailing=b"padding"))

    assert result["kind"] == "nvram"
    assert result["frame_counter"] == 17
    assert result["timestamp_us"] == 987654
    assert (result["width"], result["height"]) == (1024, 512)
    assert result["blob_offset"] == 26
    assert result["blob_bytes"] == len(blob)
    assert result["blob_sha256"] == digest(blob)
    assert result["trailing_bytes"] == len(b"padding")


@pytest.mark.parametrize(
    "payload",
    [b"", bytes(25), struct.pack("<QHQHHI", 1, 0, 2, 1024, 512, 999) + b"short", nvram_frame(b"")],
)
def test_nvram_parser_refuses_truncated_headers_and_blob_bounds(inspector, payload):
    with pytest.raises(ValueError):
        inspector.parse_nvram_header(payload)


@pytest.mark.parametrize("encoding", ["contiguous", "stride2"])
def test_mipi_parser_reads_published_fields_from_both_header_encodings(inspector, encoding):
    result = inspector.parse_mipi_header(mipi_frame(encoding=encoding))

    assert result["kind"] == "mipi"
    assert result["encoding"] == encoding
    assert result["header_revision"] == 2
    assert result["frame_counter"] == 42
    assert (result["width"], result["height"], result["mode"]) == (16, 8, 4)
    assert result["capture_count_encoded"] == 2
    assert result["capture_count"] == 3
    assert result["frequency_count_encoded"] == 3
    assert result["phase_step"] == 1
    assert result["phase_count_encoded"] == 4
    assert result["frequency_id"] == 2
    assert result["phase_shift_numerator"] == 7
    assert result["phase_shift_denominator"] == 9
    assert result["modulation_frequency_encoded"] == 8000
    assert result["modulation_frequency_hz"] == 80000000
    assert result["integration_time_raw"] == 75
    assert result["intercapture_delay_raw"] == 13


@pytest.mark.parametrize("payload", [bytes(400), b"\x31\x59" + bytes(157), b"\x31\xa5\x59\xa5" + bytes(315)])
def test_mipi_parser_refuses_bad_magic_and_incomplete_header_encodings(inspector, payload):
    with pytest.raises(ValueError):
        inspector.parse_mipi_header(payload)


def test_decimal_5931_is_not_the_hexadecimal_chip_sentinel(inspector):
    # Independent literal from the published RawPhaseStreamer.cpp condition:
    # chipId == 0x5931. Decimal 5931 is 0x172b, a different byte sequence.
    wrong = struct.pack("<H", 5931) + mipi_frame()[2:] + bytes(320)
    with pytest.raises(ValueError, match="magic"):
        inspector.parse_mipi_header(wrong)


def test_repeat_nvram_consistency_uses_blob_hash_not_transport_counters(inspector, tmp_path):
    blob = b"fixed per-camera calibration, synthetic"
    first = nvram_frame(blob, counter=1, timestamp=100)
    second = nvram_frame(blob, counter=2, timestamp=200)
    directory, _ = make_capture(tmp_path, [first, second])

    report = inspector.inspect_capture(directory)

    assert report["ok"] is True
    assert report["header_evidence"]["all_recognized"] is True
    assert report["nvram_blob_consistency"]["checked_frames"] == 2
    assert report["nvram_blob_consistency"]["distinct_blob_hashes"] == [digest(blob)]
    assert report["nvram_blob_consistency"]["consistent"] is True
    assert report["frames"][0]["integrity"]["sha256"] != report["frames"][1]["integrity"]["sha256"]
    assert report["frames"][0]["header"]["blob_sha256"] == digest(blob)
    assert_no_depth_claim(report)


def test_changed_nvram_blob_is_reported_even_when_each_file_hash_is_valid(inspector, tmp_path):
    directory, _ = make_capture(tmp_path, [nvram_frame(b"first"), nvram_frame(b"other")])
    report = inspector.inspect_capture(directory)

    assert report["ok"] is True
    assert report["nvram_blob_consistency"]["consistent"] is False
    assert set(report["nvram_blob_consistency"]["distinct_blob_hashes"]) == {digest(b"first"), digest(b"other")}
    assert_no_depth_claim(report)


def test_a_single_nvram_frame_does_not_claim_repeat_consistency(inspector, tmp_path):
    directory, _ = make_capture(tmp_path, [nvram_frame()])
    report = inspector.inspect_capture(directory)

    assert report["nvram_blob_consistency"]["checked_frames"] == 1
    assert report["nvram_blob_consistency"]["consistent"] is None


def test_duplicate_file_references_do_not_count_as_independent_nvram_repeats(inspector, tmp_path):
    directory, manifest = make_capture(tmp_path, [nvram_frame(), nvram_frame()])
    manifest["frames"][1] = dict(manifest["frames"][0])
    write_manifest(directory, manifest)
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert any("unique" in error for error in report["errors"])
    assert report.get("nvram_blob_consistency", {}).get("consistent") is not True


def test_raw_sensor_counter_wrap_is_distinct_from_host_callback_timing(inspector, tmp_path):
    directory, _ = make_capture(
        tmp_path,
        [mipi_frame(counter=65535), mipi_frame(counter=0), mipi_frame(counter=2)],
        kind="raw_transport",
    )
    report = inspector.inspect_capture(directory)

    assert report["ok"] is True
    assert report["sensor_counters"]["values"] == [65535, 0, 2]
    assert report["sensor_counters"]["modulus"] == 65536
    assert report["sensor_counters"]["deltas"] == [1, 2]
    assert report["callback_timing"]["observed_callback_rate_fps"] == 5
    assert_no_depth_claim(report)


def test_repeated_raw_payloads_are_reported_even_with_new_host_timestamps(inspector, tmp_path):
    frame = mipi_frame(counter=42)
    directory, _ = make_capture(tmp_path, [frame, frame], kind="raw_transport")
    report = inspector.inspect_capture(directory)

    assert report["raw_payload_repetition"]["distinct_hashes"] == 1
    assert report["raw_payload_repetition"]["repeated_payload_count"] == 1
    assert report["sensor_counters"]["deltas"] == [0]
    assert_no_depth_claim(report)


def test_unrecognized_raw_payload_is_not_promoted_to_depth_or_validated_structure(inspector, tmp_path):
    directory, _ = make_capture(tmp_path, [bytes(400)], kind="raw_transport")
    report = inspector.inspect_capture(directory)

    assert report["ok"] is True  # File integrity and sensor interpretation are distinct.
    assert report["header_evidence"]["recognized_frames"] == 0
    assert report["header_evidence"]["all_recognized"] is False
    assert report["frames"][0]["header_error"]
    assert_no_depth_claim(report)


def test_corrupted_frame_hash_is_rejected_before_header_interpretation(inspector, tmp_path):
    directory, manifest = make_capture(tmp_path, [nvram_frame()])
    manifest["frames"][0]["sha256"] = "0" * 64
    write_manifest(directory, manifest)
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert report["frames"][0]["integrity"]["verified"] is False
    assert "header" not in report["frames"][0]
    assert_no_depth_claim(report)


@pytest.mark.parametrize("bad_size", [0, -1, 999999, "42", True])
def test_frame_size_declaration_is_strict_and_must_match_actual_bytes(inspector, tmp_path, bad_size):
    directory, manifest = make_capture(tmp_path, [nvram_frame()])
    manifest["frames"][0]["bytes"] = bad_size
    write_manifest(directory, manifest)
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert_no_depth_claim(report)


def test_missing_frame_is_reported_without_crashing_or_claiming_success(inspector, tmp_path):
    directory, manifest = make_capture(tmp_path, [nvram_frame()])
    (directory / manifest["frames"][0]["file"]).unlink()
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert_no_depth_claim(report)


@pytest.mark.parametrize("absolute", [False, True], ids=["relative-traversal", "absolute-path"])
def test_manifest_cannot_read_a_frame_outside_capture_directory(inspector, tmp_path, absolute):
    directory, manifest = make_capture(tmp_path, [nvram_frame()])
    outside = tmp_path / "outside.bin"
    outside.write_bytes(nvram_frame())
    manifest["frames"][0]["file"] = str(outside) if absolute else "../outside.bin"
    write_manifest(directory, manifest)
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert report["frames"][0]["integrity"]["verified"] is False


def test_symlink_cannot_escape_capture_directory(inspector, tmp_path):
    directory, manifest = make_capture(tmp_path, [nvram_frame()])
    frame = directory / manifest["frames"][0]["file"]
    outside = tmp_path / "outside.bin"
    outside.write_bytes(frame.read_bytes())
    frame.unlink()
    frame.symlink_to(outside)
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert report["frames"][0]["integrity"]["verified"] is False


def test_metadata_hash_is_verified_independently_of_frame_hash(inspector, tmp_path):
    directory, manifest = make_capture(tmp_path, [nvram_frame()], metadata=[b"metadata"])
    manifest["frames"][0]["metadata_sha256"] = "f" * 64
    write_manifest(directory, manifest)
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert report["frames"][0]["integrity"]["verified"] is True
    assert report["frames"][0]["metadata_integrity"]["verified"] is False


def test_malformed_manifest_returns_an_honest_failure_report(inspector, tmp_path):
    directory = tmp_path / "capture"
    directory.mkdir()
    (directory / "manifest.json").write_text("{broken JSON")
    report = inspector.inspect_capture(directory)

    assert report["ok"] is False
    assert_no_depth_claim(report)


def test_cli_emits_machine_readable_results_without_touching_capture_files(tmp_path):
    directory, manifest = make_capture(tmp_path, [nvram_frame()])
    original = (directory / "manifest.json").read_bytes()
    result = subprocess.run(
        [sys.executable, "-B", str(INSPECTOR_PATH), str(directory)],
        capture_output=True, text=True, timeout=10, check=False,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert_no_depth_claim(report)
    assert (directory / "manifest.json").read_bytes() == original
    assert sorted(path.name for path in directory.iterdir()) == [manifest["frames"][0]["file"], "manifest.json"]
