"""Synthetic record chains validate bounded extraction, not physical semantics."""

import hashlib
import json
import struct
import zlib

import pytest

from experimental.femto_macos import unit_calibration as calibration


def chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def png(*, width=2, height=2, bits=8, color=0, raw=b"\0\x01\x02\0\x03\x04"):
    ihdr = struct.pack(">IIBBBBB", width, height, bits, color, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def record(kind, payload=b""):
    length = 24 + len(payload)
    length = (length + 7) // 8 * 8
    result = bytearray(length)
    struct.pack_into("<II", result, 0, (0x4A50 << 16) | kind, length)
    result[24:24 + len(payload)] = payload
    return result


def blob(*records):
    result = bytearray(256)
    result[:4] = bytes([3, 3, 1, 3])
    struct.pack_into("<I", result, 20, 240)
    result.extend(b"".join(records))
    struct.pack_into("<I", result, 8, len(result))
    return bytes(result)


def png_record(*, mode=4, width=2, height=2, scalar=1.0):
    image = png()
    payload = bytearray(32)
    struct.pack_into("<HHI2f", payload, 0, mode, 0, len(image), scalar, 2.0)
    struct.pack_into("<4H", payload, 24, height, width, 0, 0)
    return record(0x249, payload + image)


def frequency_record(*, mode=4, index=0, frequency=19800, coefficient=0.1):
    payload = bytearray(32)
    struct.pack_into("<BBH", payload, 0, mode, index, frequency)
    struct.pack_into("<4H", payload, 16, 576, 640, 180, 192)
    struct.pack_into("<2f", payload, 24, coefficient, 0.2)
    return record(0x450, payload)


def test_png_round_trip_has_exact_pixels_but_unknown_physical_meaning():
    result = calibration.inspect_png(png())
    assert (result["width"], result["height"], result["dtype"]) == (2, 2, "uint8")
    assert result["minimum"] == 1
    assert result["maximum"] == 4
    assert result["decoded_pixels_sha256"] == hashlib.sha256(bytes([1, 2, 3, 4])).hexdigest()
    assert result["physical_meaning_validated"] is False


@pytest.mark.parametrize("image", [b"", png()[:-1], png() + b"junk", png(bits=16), png(color=2),
                                   png(width=4097), png(width=0), png(raw=b"\0\x01"),
                                   png(raw=b"\5\x01\x02\0\x03\x04")])
def test_rejects_invalid_png_format_dimensions_and_inflated_size(image):
    with pytest.raises(ValueError):
        calibration.inspect_png(image)


def test_bad_png_crc_is_rejected_before_decoding():
    image = bytearray(png())
    image[29] ^= 1
    with pytest.raises(ValueError, match="CRC"):
        calibration.inspect_png(bytes(image))


def test_png_compressed_data_cannot_inflate_past_declared_grid():
    image = png(raw=bytes(100000))
    with pytest.raises(ValueError, match="data size"):
        calibration.inspect_png(image)


def test_complete_record_chain_retains_frequency_and_image_as_candidates():
    data = blob(record(0x999), frequency_record(), frequency_record(index=1, frequency=18900), png_record())
    result = calibration.inspect_unit_blob(data)
    assert result["complete_record_chain"] is True
    assert result["record_count"] == 4
    assert result["records"][1]["frequency_hz_candidate"] == 198_000_000
    assert result["records"][2]["frequency_hz_candidate"] == 189_000_000
    assert result["records"][1]["coefficient_array_uninterpreted"]["physical_units_validated"] is False
    assert result["records"][3]["png"]["decoded_pixels_sha256"] == hashlib.sha256(bytes([1, 2, 3, 4])).hexdigest()
    assert result["factory_corrections_decoded"] is False
    assert result["calibrated_depth_available"] is False
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("data", [b"", bytes(255), blob(record(0x999))[:-1], blob(record(0x999)) + b"\0"])
def test_blob_length_and_bounds_are_checked(data):
    with pytest.raises(ValueError):
        calibration.inspect_unit_blob(data)


@pytest.mark.parametrize(("offset", "value"), [(0, 0), (20, 241), (256, 0), (260, 16), (260, 25), (260, 8000)])
def test_container_revision_and_record_boundaries_cannot_be_guessed(offset, value):
    data = bytearray(blob(record(0x999)))
    struct.pack_into("<I", data, offset, value)
    with pytest.raises(ValueError):
        calibration.inspect_unit_blob(bytes(data))


@pytest.mark.parametrize("records", [
    (frequency_record(), frequency_record()),
    (png_record(), png_record()),
    (png_record(width=3),),
    (png_record(scalar=float("nan")),),
    (frequency_record(coefficient=float("inf")),),
    (frequency_record(frequency=0),),
    (frequency_record(frequency=50001),),
    (record(0x450, bytes(24)),),
])
def test_ambiguous_or_invalid_mode_records_are_refused(records):
    with pytest.raises(ValueError):
        calibration.inspect_unit_blob(blob(*records))


def test_record_count_is_bounded(monkeypatch):
    monkeypatch.setattr(calibration, "MAX_RECORDS", 2)
    with pytest.raises(ValueError, match="excessive"):
        calibration.inspect_unit_blob(blob(record(0x999), record(0x999), record(0x999)))


def test_optical_field_order_is_preserved_without_promoting_to_intrinsics():
    entry = record(0x347, bytes(72))
    struct.pack_into("<2H", entry, 24, 1024, 1024)
    struct.pack_into("<14f", entry, 40, *range(14))
    fields = calibration.inspect_unit_blob(blob(entry))["records"][0]["optical_fields_candidate"]
    assert fields["float32_values_in_stored_order"] == list(range(14))
    assert fields["coefficient_semantics_validated"] is False


def test_documented_geometry_maps_all_fourteen_fields_without_validating_projection():
    entry = record(0x347, bytes(72))
    struct.pack_into("<4H", entry, 24, 1024, 1024, 180, 192)
    entry[32:34] = bytes([4, 2])
    struct.pack_into("<I", entry, 36, 7)
    struct.pack_into("<14f", entry, 40, *range(10, 24))

    result = calibration.inspect_unit_blob(blob(entry))
    geometry = result["records"][0]["documented_geometry"]

    assert geometry["fields"] == {"Fc1": 10, "Fc2": 11, "cc1": 12, "cc2": 13, "Cx": 14, "Cy": 15,
                                  "Kc1": 16, "Kc2": 17, "Kc3": 18, "Kc4": 19, "Kc5": 20, "Kc6": 21,
                                  "Tx": 22, "Ty": 23}
    assert geometry["grid"] == {"height": 1024, "width": 1024, "crop_row": 180, "crop_column": 192}
    assert geometry["mode"] == 4
    assert geometry["pixel_binning"] == 2
    assert geometry["camera_model_raw"] == 7
    assert geometry["field_layout_documented"] is True
    assert geometry["projection_model_validated"] is False
    assert result["records"][0]["block_id"] == ord("G")
    assert result["records"][0]["block_version"] == 3


def test_illumination_mode_and_binning_are_separate_bytes_not_one_large_mode():
    entry = png_record()
    entry[25] = 2
    entry[26] = 1
    struct.pack_into("<3hh", entry, 40, 10, -20, 30, 1000)

    parsed = calibration.inspect_unit_blob(blob(entry))["records"][0]
    illumination = parsed["documented_illumination_profile"]

    assert parsed["mode_candidate"] == 4
    assert illumination["pixel_binning"] == 2
    assert illumination["laser"] == 1
    assert illumination["sensor_to_light_source_offset_raw"] == [10, -20, 30]
    assert illumination["target_distance_raw"] == 1000
    assert illumination["profile_encoding"] == "PNG"
    assert illumination["phase_offset_table"] is False


@pytest.mark.parametrize(("height", "width", "row_count", "column_count", "values", "matches"), [
    (2, 2, 3, 2, 10, True),
    (3, 3, 1, 1, 8, True),
    (2, 2, 3, 2, 8, False),
])
def test_documented_phase_coefficients_partition_matches_payload_only_when_counts_agree(
    height, width, row_count, column_count, values, matches
):
    entry = record(0x450, bytes(24 + values * 4))
    struct.pack_into("<BBH", entry, 24, 4, 0, 19800)
    struct.pack_into("<HBB", entry, 28, 100, row_count, column_count)
    struct.pack_into("<4H", entry, 40, height, width, 0, 0)

    phase = calibration.inspect_unit_blob(blob(entry))["records"][0]["documented_phase_offset_layout"]

    assert phase["row_values"] == height * row_count
    assert phase["column_values"] == width * column_count
    assert phase["partition_matches_record_size"] is matches
    assert phase["correction_equation_validated"] is False


@pytest.fixture
def nvram_factory(tmp_path, monkeypatch):
    def create(blobs):
        entries, inspected = [], []
        for index, value in enumerate(blobs):
            name = f"frame{index}.bin"
            payload = b"PREFIX" + value
            (tmp_path / name).write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            entries.append({"file": name, "bytes": len(payload), "sha256": digest})
            inspected.append({"file": name, "integrity": {"sha256": digest, "bytes": len(payload)},
                              "header": {"kind": "nvram", "framed_blob_bounds_valid": True,
                                         "blob_offset": 6, "blob_bytes": len(value)}})
        device = {"serial": "SYNTHETIC-ONLY"}
        (tmp_path / "manifest.json").write_text(json.dumps({"device": device, "frames": entries}))
        report = {"ok": True, "file_integrity_verified": True, "device": device, "frames": inspected}
        monkeypatch.setattr(calibration, "inspect_capture", lambda _: report)
        return tmp_path, report
    return create


def test_identical_verified_nvram_reads_produce_one_bound_inventory(nvram_factory):
    data = blob(png_record())
    capture, _ = nvram_factory([data, data])
    result = calibration.inspect_nvram_capture(capture)
    assert result["provenance"]["matching_reads"] == 2
    assert result["provenance"]["device"]["serial"] == "SYNTHETIC-ONLY"
    assert result["blob_sha256"] == hashlib.sha256(data).hexdigest()


def test_inconsistent_nvram_blobs_cannot_be_combined(nvram_factory):
    capture, _ = nvram_factory([blob(frequency_record()), blob(frequency_record(frequency=18900))])
    with pytest.raises(ValueError, match="disagree"):
        calibration.inspect_nvram_capture(capture)


def test_nvram_payload_swap_after_inspection_is_detected(nvram_factory):
    capture, _ = nvram_factory([blob(frequency_record())])
    payload = bytearray((capture / "frame0.bin").read_bytes())
    payload[-1] ^= 1
    (capture / "frame0.bin").write_bytes(payload)
    with pytest.raises(ValueError, match="changed after integrity"):
        calibration.inspect_nvram_capture(capture)


def test_inspection_cannot_change_device_identity(nvram_factory):
    capture, inspected = nvram_factory([blob(frequency_record())])
    inspected["device"] = {"serial": "SOME-OTHER-CAMERA"}
    with pytest.raises(ValueError, match="identity changed"):
        calibration.inspect_nvram_capture(capture)


def test_nvram_requires_recognized_bounded_envelope(nvram_factory):
    capture, inspected = nvram_factory([blob(frequency_record())])
    inspected["frames"][0]["header"]["framed_blob_bounds_valid"] = False
    with pytest.raises(ValueError, match="bounded NVRAM"):
        calibration.inspect_nvram_capture(capture)
