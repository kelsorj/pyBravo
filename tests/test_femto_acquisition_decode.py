"""Synthetic acquisition evidence never implies an established depth decoder."""

import hashlib
import json
import struct

import numpy as np
import pytest

from experimental.femto_macos import acquisition_decode as acquisition


def header(*, capture=0, counter=42, frequency_id=0, frequency=19800):
    result = bytearray(160)
    struct.pack_into("<HH", result, 0, 0x5931, 2)
    struct.pack_into("<HHHH", result, 8, counter, 0, 640, 576)
    struct.pack_into("<H", result, 22, 11)
    struct.pack_into("<H", result, 56, 1649)
    struct.pack_into("<H", result, 96, 4)
    struct.pack_into("<H", result, 98, capture | (8 << 6) | (2 << 12))
    struct.pack_into("<H", result, 100, (2 << 4) | (frequency_id << 8))
    struct.pack_into("<H", result, 104, 6 << 9)
    struct.pack_into("<H", result, 106, frequency)
    struct.pack_into("<i", result, 128, 31500)
    return bytes(result)


def raw_frame(first_header=None):
    result = bytearray(acquisition.TRANSPORT_BYTES)
    result[:320:2] = first_header or header()
    return result


def test_sdk_tail_preparation_preserves_samples_and_marks_only_synthetic_tail():
    frame = raw_frame()
    struct.pack_into("<H", frame, 320, 123)
    struct.pack_into("<H", frame, acquisition.RAW_BYTES - 576 * 2, 456)
    struct.pack_into("<H", frame, acquisition.RAW_BYTES, 2047)

    codes, observed = acquisition.extract_codewords(bytes(frame))

    assert codes.shape == observed.shape == (9, 576, 640)
    assert codes.dtype == np.uint16
    assert codes[0, 0, 0] == 123
    assert codes.reshape(-1)[-160] == 456
    assert observed.sum() == 9 * 576 * 640 - 160
    assert observed.reshape(-1)[:-160].all()
    assert not observed.reshape(-1)[-160:].any()


@pytest.mark.parametrize("payload", [b"", bytes(acquisition.TRANSPORT_BYTES - 1),
                                     bytearray(acquisition.TRANSPORT_BYTES)])
def test_requires_exact_immutable_transport_payload(payload):
    with pytest.raises(ValueError, match="exact mode-4"):
        acquisition.extract_codewords(payload)


@pytest.mark.parametrize(("offset", "value"), [(2, 3), (12, 320), (14, 288), (22, 12),
                                                (96, 5), (98, 7 << 6)])
def test_refuses_unsupported_first_header(offset, value):
    h = bytearray(header())
    struct.pack_into("<H", h, offset, value)
    with pytest.raises(ValueError, match="Unsupported acquisition"):
        acquisition.extract_codewords(bytes(raw_frame(h)))


def test_eleven_bit_limit_is_checked_after_preparing_input():
    frame = raw_frame()
    struct.pack_into("<H", frame, 320 + 100, 2048)
    with pytest.raises(ValueError, match="eleven-bit"):
        acquisition.extract_codewords(bytes(frame))


def test_nonzero_ignored_header_padding_is_explicitly_unsupported():
    frame = raw_frame()
    frame[1:320:2] = bytes([0xA5]) * 160
    with pytest.raises(ValueError, match="padding"):
        acquisition.inspect_acquisition(bytes(frame))


def test_one_observed_header_does_not_invent_other_frequencies_or_depth():
    report = acquisition.inspect_acquisition(bytes(raw_frame()))

    assert report["observed_header_count"] == 1
    assert report["observed_frequencies_hz_by_id"] == {"0": 198_000_000}
    assert report["all_capture_metadata_present"] is False
    assert report["sample_numeric_encoding_validated"] is False
    assert report["sample_order_validated"] is False
    assert report["metric_depth_available"] is False
    assert report["sdk_temperature_inputs"]["laser_temperature_c"] == 31.5
    assert report["sdk_temperature_inputs"]["sensor_temperature_c"] == pytest.approx(29.99082, abs=1e-4)
    assert report["sdk_copied_tail_samples"] == 160
    json.dumps(report, allow_nan=False)


def test_header_search_accepts_independent_encodings_and_rejects_inconsistent_counters():
    frame = raw_frame()
    frame[1000:1160] = header(capture=1, frequency_id=1, frequency=18900)
    frame[2000:2320:2] = header(capture=2, frequency_id=2, frequency=5400)
    frame[3000:3160] = header(capture=3, counter=99)

    found = acquisition.find_headers(bytes(frame))

    assert [item["byte_offset"] for item in found] == [0, 1000, 2000]
    assert [item["modulation_frequency_hz"] for item in found] == [198_000_000, 189_000_000, 54_000_000]


def test_header_search_refuses_unbounded_repeated_coherent_headers():
    frame = raw_frame()
    frame[1000:1000 + 160 * 17] = header(capture=1) * 17
    with pytest.raises(ValueError, match="More coherent"):
        acquisition.find_headers(bytes(frame))


def test_conflicting_frequency_id_values_are_not_silently_overwritten():
    frame = raw_frame()
    frame[1000:1320:2] = header(capture=1, frequency_id=0, frequency=18900)
    with pytest.raises(ValueError, match="[Ff]requency"):
        acquisition.inspect_acquisition(bytes(frame))


def test_conflicting_capture_id_phase_metadata_is_not_accepted():
    frame = raw_frame()
    frame[1000:1320:2] = header(capture=0, frequency_id=1, frequency=18900)
    with pytest.raises(ValueError, match="[Cc]apture"):
        acquisition.inspect_acquisition(bytes(frame))


@pytest.fixture
def capture_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(acquisition, "inspect_acquisition", lambda _: {"all_capture_metadata_present": False})

    def create(payloads):
        frames = []
        for index, payload in enumerate(payloads):
            name = f"frame{index}.bin"
            (tmp_path / name).write_bytes(payload)
            frames.append({"file": name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()})
        (tmp_path / "manifest.json").write_text(json.dumps({"frames": frames}))
        verified = [{"file": frame["file"], "integrity": {"bytes": frame["bytes"], "sha256": frame["sha256"]}}
                    for frame in frames]
        monkeypatch.setattr(acquisition, "inspect_capture", lambda _: {"file_integrity_verified": True, "frames": verified})
        return tmp_path
    return create


def test_distinct_payloads_are_counted_without_promoting_repeated_frames(capture_factory):
    report = acquisition.analyze_capture(capture_factory([b"AA", b"BB", b"AA"]))
    assert report["distinct_frames"] == 2
    assert [f["duplicate_payload"] for f in report["frames"]] == [False, False, True]
    assert report["metric_depth_available"] is False


def test_capture_changed_after_integrity_check_is_rejected(capture_factory):
    capture = capture_factory([b"AA"])
    (capture / "frame0.bin").write_bytes(b"BB")
    with pytest.raises(ValueError, match="changed after integrity"):
        acquisition.analyze_capture(capture)


def test_failed_initial_integrity_prevents_analysis(capture_factory, monkeypatch):
    capture = capture_factory([b"AA"])
    monkeypatch.setattr(acquisition, "inspect_capture", lambda _: {"file_integrity_verified": False})
    with pytest.raises(ValueError, match="integrity"):
        acquisition.analyze_capture(capture)
