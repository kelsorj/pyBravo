"""Bounded inspection of the recorded Bolt mode-4 acquisition layout.

This decodes published acquisition metadata and exposes engine-input codewords.
It does not infer missing frequency headers or assign metric meaning to codes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path

import numpy as np

from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    _CaptureReader,
    inspect_capture,
    parse_mipi_header,
)

WIDTH = 640
HEIGHT = 576
CAPTURES = 9
HEADER_BYTES = 320
RAW_BYTES = WIDTH * HEIGHT * CAPTURES * 2
TRANSPORT_BYTES = 7680 * 434 * 2
SOURCE = "https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/rawphase/RawPhaseStreamer.cpp"
HEADER_SOURCE = "https://github.com/orbbec/OrbbecSDK_v2/blob/v2.10.6/src/device/femtobolt/rawphase/depthengine/YeatsFrameHdr.h"


def _payload(value: bytes) -> bytes:
    if not isinstance(value, bytes) or len(value) != TRANSPORT_BYTES:
        raise ValueError("Only an exact mode-4 7680 by 434 uint16 transport payload is supported")
    header = parse_mipi_header(value)
    expected = {"encoding": "stride2", "header_revision": 2, "width": WIDTH,
                "height": HEIGHT, "mode": 4, "capture_count": CAPTURES,
                "capture_id": 0, "output_format_raw": 11}
    if any(header.get(key) != wanted for key, wanted in expected.items()):
        raise ValueError("Unsupported acquisition header or output format")
    if any(value[1:HEADER_BYTES:2]):
        raise ValueError("Unsupported nonzero padding in the observed stride-2 header")
    return value


def extract_codewords(payload: bytes) -> tuple[np.ndarray, np.ndarray]:
    """Return SDK-prepared candidate planes and a non-synthesized sample mask.

    The upstream streamer's tail copy supplies 160 codewords beyond the original
    raw-data boundary. These bytes are copied from earlier in the frame, so the
    corresponding samples cannot count as independent sensor observations.
    The arrangement remains mode-specific empirical evidence, not general depth.
    """
    data = _payload(payload)
    prepared = bytearray(data[:RAW_BYTES + HEADER_BYTES])
    copied_from = RAW_BYTES - HEIGHT * 2
    prepared[RAW_BYTES:RAW_BYTES + HEADER_BYTES] = data[copied_from:copied_from + HEADER_BYTES]
    codes = np.frombuffer(prepared, dtype="<u2", offset=HEADER_BYTES,
                          count=WIDTH * HEIGHT * CAPTURES).reshape(CAPTURES, HEIGHT, WIDTH).copy()
    if np.any(codes > 2047):
        raise ValueError("Observed mode-4 codewords exceed the supported eleven-bit field")
    observed = np.ones(codes.shape, dtype=bool)
    observed.reshape(-1)[-HEADER_BYTES // 2:] = False
    return codes, observed


def find_headers(payload: bytes) -> list[dict]:
    """Find coherent revision-2 published headers in contiguous/stride-2 form.

    All byte offsets are searched. A magic match alone is not a header: image
    dimensions, mode, capture count, frame counter and output format must agree
    with the first header. At most sixteen coherent headers are accepted.
    """
    data = _payload(payload)
    first = parse_mipi_header(data)
    results = []
    for encoding, pattern, size in (("contiguous", b"\x31\x59\x02\x00", 160),
                                    ("stride2", b"\x31\x00\x59\x00\x02\x00\x00\x00", 320)):
        start = 0
        while True:
            offset = data.find(pattern, start)
            if offset < 0:
                break
            start = offset + 1
            if offset + size > len(data):
                continue
            candidate = parse_mipi_header(data[offset:offset + size])
            if any(candidate[key] != first[key] for key in
                   ("header_revision", "width", "height", "mode", "capture_count",
                    "frame_counter", "output_format_raw")):
                continue
            if candidate["capture_id"] >= CAPTURES:
                continue
            normalized = data[offset:offset + size:2] if encoding == "stride2" else data[offset:offset + size]
            candidate.update(byte_offset=offset, dump_type=struct.unpack_from("<H", normalized, 108)[0] & 15,
                             temperature_adc_raw=struct.unpack_from("<H", normalized, 56)[0],
                             capture_timer_start_raw=struct.unpack_from("<I", normalized, 48)[0],
                             capture_timer_end_raw=struct.unpack_from("<I", normalized, 52)[0])
            results.append(candidate)
            if len(results) > 16:
                raise ValueError("More coherent acquisition headers than the published bound")
    return sorted(results, key=lambda item: item["byte_offset"])


def inspect_acquisition(payload: bytes) -> dict:
    """Report directly observed fields separately from phase-layout hypotheses."""
    codes, observed = extract_codewords(payload)
    headers = find_headers(payload)
    first = headers[0]
    frequencies = {}
    captures = {}
    for header in headers:
        frequency_id, frequency = header["frequency_id"], header["modulation_frequency_hz"]
        if frequency_id in frequencies and frequencies[frequency_id] != frequency:
            raise ValueError("Acquisition headers conflict on a modulation frequency")
        frequencies[frequency_id] = frequency
        identity = tuple(header[key] for key in ("frequency_id", "phase_step", "phase_shift_numerator",
                                                 "phase_shift_denominator", "modulation_frequency_hz"))
        capture_id = header["capture_id"]
        if capture_id in captures and captures[capture_id] != identity:
            raise ValueError("Acquisition headers conflict on a capture's phase metadata")
        captures[capture_id] = identity
    normalized = payload[:HEADER_BYTES:2]
    adc_word = struct.unpack_from("<H", normalized, 56)[0]
    laser_milli_c = struct.unpack_from("<i", normalized, 128)[0]
    # Reproduce the public adapter's hardcoded float32 temperature conversion;
    # this is not an independently verified per-unit calibration.
    slope = np.float32(5.45)
    offset = np.float32(1927) - np.float32(20739 >> 8) * slope
    sensor_c = float((np.float32(adc_word & 0xFFF) - offset) / slope)
    # The published streamer explicitly adds one to nCaptures. Phase/frequency
    # counts are retained encoded because the source does not expand them here.
    return {
        "schema_version": 1, "kind": "MODE4_ACQUISITION_EVIDENCE_NOT_DEPTH",
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "headers": headers, "observed_header_count": len(headers),
        "observed_frequencies_hz_by_id": {str(key): val for key, val in frequencies.items()},
        "frequency_count_encoded": first["frequency_count_encoded"],
        "phase_count_encoded": first["phase_count_encoded"],
        "all_capture_metadata_present": {h["capture_id"] for h in headers} == set(range(CAPTURES)),
        "candidate_plane_shape": list(codes.shape),
        "codeword_min": int(codes.min()), "codeword_max": int(codes.max()),
        "eleven_bit_field_verified": True, "sample_numeric_encoding_validated": False,
        "sample_order_validated": False, "metric_depth_available": False,
        "sdk_temperature_inputs": {
            "sensor_adc_raw": adc_word & 0xFFF, "sensor_adc_overrun": bool(adc_word & 0x1000),
            "laser_temperature_milli_c_raw": laser_milli_c,
            "sensor_temperature_c": sensor_c, "laser_temperature_c": laser_milli_c / 1000.0,
            "source": "Published adapter constants and header fields; not independently calibrated",
        },
        "non_synthesized_samples": int(observed.sum()),
        "sdk_copied_tail_samples": int((~observed).sum()),
        "source_byte_mapping": {
            "original_sample_start": HEADER_BYTES, "original_sample_end_exclusive": RAW_BYTES,
            "sdk_tail_copy_source_start": RAW_BYTES - HEIGHT * 2,
            "sdk_tail_copy_destination_start": RAW_BYTES, "sdk_tail_copy_bytes": HEADER_BYTES,
            "ignored_transport_tail_bytes": len(payload) - RAW_BYTES,
        },
        "unresolved": ["Subsequent frequency and phase settings are unavailable when their headers are absent",
                       "Eleven-bit codeword bounds do not establish signedness or companding",
                       "The nine-plane spatial layout is empirical and specific to this recorded mode",
                       "Copied tail samples must not be counted as independently observed pixels"],
        "sources": [SOURCE, HEADER_SOURCE],
    }


def analyze_capture(directory: str | Path) -> dict:
    """Verify retained files and inspect every distinct raw frame, offline."""
    directory = Path(directory).resolve(strict=True)
    integrity = inspect_capture(directory)
    if not integrity["file_integrity_verified"]:
        raise ValueError("Capture integrity verification failed")
    reader = _CaptureReader(directory)
    try:
        manifest_bytes = reader.read("manifest.json", 1024 * 1024)
        manifest = json.loads(manifest_bytes)
        saved_frames = manifest.get("frames", [])
        verified_frames = integrity["frames"]
        if len(saved_frames) != len(verified_frames):
            raise ValueError("Capture manifest changed after integrity verification")
        for saved, verified in zip(saved_frames, verified_frames):
            if (saved.get("file") != verified["file"]
                    or saved.get("bytes") != verified["integrity"]["bytes"]
                    or saved.get("sha256", "").lower() != verified["integrity"]["sha256"]):
                raise ValueError("Capture manifest changed after integrity verification")
        frames = []
        hashes = set()
        for saved in saved_frames:
            payload = reader.read(saved["file"], MAX_FRAME_BYTES, saved["bytes"])
            digest = hashlib.sha256(payload).hexdigest()
            if digest != saved["sha256"].lower():
                raise ValueError("Capture changed after integrity verification")
            report = inspect_acquisition(payload)
            report.update(file=saved["file"], duplicate_payload=digest in hashes)
            hashes.add(digest)
            frames.append(report)
    finally:
        reader.close()
    return {"schema_version": 1, "kind": "MODE4_ACQUISITION_EVIDENCE_NOT_DEPTH",
            "frames": frames, "distinct_frames": len(hashes),
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "all_capture_metadata_present": all(f["all_capture_metadata_present"] for f in frames),
            "metric_depth_available": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = analyze_capture(args.capture)
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps({"output": str(args.output), "distinct_frames": report["distinct_frames"],
                      "all_capture_metadata_present": report["all_capture_metadata_present"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
