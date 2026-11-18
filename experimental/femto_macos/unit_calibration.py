"""Inspect the recorded camera's bounded calibration container, without depth.

The retained unit uses the published CCB record layouts cited below. Extracting
named fields does not validate their correction equations or physical accuracy.
This module never substitutes another unit's calibration or itself produces
depth; the vendor engine consumes the original complete blob separately.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import struct
import zlib
from pathlib import Path

import numpy as np
from PIL import Image

from experimental.femto_macos.inspect_capture import (
    MAX_FRAME_BYTES,
    MAX_MANIFEST_BYTES,
    _CaptureReader,
    inspect_capture,
)

MAX_BLOB_BYTES = 2 * 1024 * 1024
MAX_RECORDS = 1024
MAX_PNG_PIXELS = 4 * 1024 * 1024
RECORD_START = 256
SUPPORTED_BLOCK_CALIB_VERSION = 0x4A50
SCHEMA_SOURCE = (
    "https://github.com/analogdevicesinc/ToF/blob/"
    "d2861d674386f287b6dcd9ae41d6192e1c6bcc7f/"
    "sdk/common/adi/ccb/include/TOF_Calibration_Types.h"
)
SCHEMA_SOURCE_SHA256 = "fae89138c1d108dce65f383086d595ce8c143c17486ddc3d0f338a01dc58d7b4"
GEOMETRY_FIELDS = ("Fc1", "Fc2", "cc1", "cc2", "Cx", "Cy", "Kc1", "Kc2",
                   "Kc3", "Kc4", "Kc5", "Kc6", "Tx", "Ty")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text(data: bytes) -> str:
    return data.split(b"\0", 1)[0].decode("ascii", errors="replace")


def inspect_png(data: bytes) -> dict:
    """Validate a bounded, 8-bit grayscale PNG and summarize its decoded pixels."""
    if not 45 <= len(data) <= MAX_BLOB_BYTES or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Expected a bounded PNG signature")
    offset = 8
    width = height = 0
    compressed = bytearray()
    kinds = []
    while offset < len(data):
        if offset + 12 > len(data):
            raise ValueError("Truncated PNG chunk header")
        length = struct.unpack_from(">I", data, offset)[0]
        kind = data[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(data):
            raise ValueError("PNG chunk extends beyond its bounded record")
        payload = data[offset + 8:offset + 8 + length]
        crc = struct.unpack_from(">I", data, offset + 8 + length)[0]
        if zlib.crc32(kind + payload) != crc:
            raise ValueError("PNG chunk CRC mismatch")
        if not kinds and kind != b"IHDR":
            raise ValueError("PNG must begin with IHDR")
        if kind == b"IHDR":
            if kinds or length != 13:
                raise ValueError("Invalid or repeated PNG IHDR")
            width, height, bits, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", payload)
            if (not 1 <= width <= 4096 or not 1 <= height <= 4096
                    or width * height > MAX_PNG_PIXELS):
                raise ValueError("PNG dimensions exceed the bounded calibration grid")
            if (bits, color, compression, filtering, interlace) != (8, 0, 0, 0, 0):
                raise ValueError("Only observed 8-bit noninterlaced grayscale calibration PNGs are supported")
        elif kind == b"IDAT":
            if b"IDAT" in kinds and kinds[-1] != b"IDAT":
                raise ValueError("PNG IDAT chunks must be consecutive")
            compressed.extend(payload)
        elif kind == b"IEND":
            if length or end != len(data) or not compressed:
                raise ValueError("Invalid PNG ending or missing image data")
        elif kind[0] & 32 == 0:
            raise ValueError("Unsupported critical PNG chunk")
        kinds.append(kind)
        offset = end
        if len(kinds) > MAX_RECORDS:
            raise ValueError("Excessive PNG chunk count")
    if not kinds or kinds[-1] != b"IEND":
        raise ValueError("PNG lacks its final IEND")
    expected = height * (width + 1)
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(bytes(compressed), expected + 1)
    except zlib.error as exc:
        raise ValueError("Invalid compressed calibration PNG data") from exc
    if len(raw) != expected or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError("PNG data size does not match its declared image grid")
    if any(raw[row * (width + 1)] > 4 for row in range(height)):
        raise ValueError("PNG scanline uses an unsupported filter")
    with Image.open(io.BytesIO(data)) as image:
        pixels = np.asarray(image)
        if pixels.shape != (height, width) or pixels.dtype != np.uint8:
            raise ValueError("Decoded PNG does not match the checked grayscale grid")
        return {"width": width, "height": height, "dtype": "uint8", "bytes": len(data),
                "png_sha256": _sha(data), "decoded_pixels_sha256": _sha(pixels.tobytes()),
                "minimum": int(pixels.min()), "maximum": int(pixels.max()),
                "physical_meaning_validated": False}


def _grid(payload: bytes, offset: int) -> dict:
    height, width, crop_row, crop_column = struct.unpack_from("<4H", payload, offset)
    if not 1 <= height <= 2048 or not 1 <= width <= 2048:
        raise ValueError("Mode record contains an implausible candidate grid")
    return {"height": height, "width": width, "crop_row": crop_row, "crop_column": crop_column}


def inspect_unit_blob(blob: bytes) -> dict:
    """Walk the complete observed record chain; reject gaps, overruns and aliases.

    Published field names establish layout. Values labelled candidate still
    require validation of units, mode selection, and reconstruction equations.
    """
    if not isinstance(blob, bytes) or not RECORD_START <= len(blob) <= MAX_BLOB_BYTES:
        raise ValueError("Expected a bounded calibration blob of at least 256 bytes")
    if struct.unpack_from("<I", blob, 8)[0] != len(blob):
        raise ValueError("Calibration blob declared length does not match supplied bytes")
    if blob[:4] != bytes([3, 3, 1, 3]) or struct.unpack_from("<I", blob, 20)[0] != 240:
        raise ValueError("Unsupported calibration container revision or header layout")
    records = []
    png_modes = set()
    mode_frequencies = set()
    offset = RECORD_START
    while offset < len(blob):
        if offset + 24 > len(blob) or len(records) >= MAX_RECORDS:
            raise ValueError("Truncated or excessive calibration records")
        tag, length = struct.unpack_from("<II", blob, offset)
        if tag >> 16 != SUPPORTED_BLOCK_CALIB_VERSION:
            raise ValueError("Unsupported calibration record calibration version")
        if length < 24 or length % 8 or offset + length > len(blob):
            raise ValueError("Calibration record size is invalid or extends past the blob")
        record_type = tag & 65535
        data = blob[offset:offset + length]
        record = {"offset": offset, "bytes": length, "type": record_type,
                  "type_hex": f"0x{record_type:04x}", "sha256": _sha(data),
                  "block_id": tag & 255, "block_version": (tag >> 8) & 255,
                  "block_calibration_version": tag >> 16}
        if record_type == 0x249:
            if length < 104:
                raise ValueError("Truncated mode PNG metadata")
            mode, pixel_binning, laser, reserved, png_bytes = struct.unpack_from("<4BI", data, 24)
            if mode in png_modes:
                raise ValueError("Repeated mode-specific PNG record")
            png_modes.add(mode)
            if png_bytes < 45 or 56 + png_bytes > length or length - 56 - png_bytes >= 8:
                raise ValueError("PNG length does not fit its aligned record")
            scalars = struct.unpack_from("<2f", data, 32)
            if not all(math.isfinite(x) for x in scalars):
                raise ValueError("Mode PNG scalars must be finite")
            grid = _grid(data, 48)
            png = inspect_png(data[56:56 + png_bytes])
            if (png["width"], png["height"]) != (grid["width"], grid["height"]):
                raise ValueError("PNG grid disagrees with its mode record")
            record.update(mode_candidate=mode, flags_raw=laser | reserved << 8, grid_candidate=grid,
                          scalars_uninterpreted=list(scalars), png=png,
                          padding_bytes=length - 56 - png_bytes)
            record["documented_illumination_profile"] = {
                "pixel_binning": pixel_binning, "laser": laser,
                "ab_scale": scalars[0], "target_reflectivity": scalars[1],
                "sensor_to_light_source_offset_raw": list(struct.unpack_from("<3h", data, 40)),
                "target_distance_raw": struct.unpack_from("<h", data, 46)[0],
                "profile_encoding": "PNG", "phase_offset_table": False}
        elif record_type in (0x450, 0x53):
            minimum = 48 if record_type == 0x450 else 40
            if length < minimum or record_type == 0x450 and length == minimum:
                raise ValueError("Truncated candidate frequency record")
            mode, frequency_index, frequency_code = struct.unpack_from("<BBH", data, 24)
            key = (record_type, mode, frequency_index)
            if key in mode_frequencies:
                raise ValueError("Repeated mode/frequency record identity")
            mode_frequencies.add(key)
            if not 1 <= frequency_code <= 50000:
                raise ValueError("Candidate modulation-frequency code is out of bounds")
            record.update(mode_candidate=mode, frequency_index_candidate=frequency_index,
                          frequency_code_raw=frequency_code,
                          frequency_hz_candidate=frequency_code * 10000,
                          grid_candidate=_grid(data, 40 if record_type == 0x450 else 32))
            if record_type == 0x450:
                values = np.frombuffer(data[48:], dtype="<f4")
                if not np.isfinite(values).all():
                    raise ValueError("Candidate coefficient array contains nonfinite values")
                record["coefficient_array_uninterpreted"] = {"count": int(values.size),
                    "minimum": float(values.min()), "maximum": float(values.max()),
                    "sha256": _sha(data[48:]), "physical_units_validated": False}
                n_rows, n_cols = data[30], data[31]
                grid = record["grid_candidate"]
                row_values = grid["height"] * n_rows
                column_values = grid["width"] * n_cols
                # Published P0 layout adds padding for an odd row/column count.
                row_padded = row_values + grid["height"] % 2
                column_padded = column_values + grid["width"] % 2
                partition_valid = n_rows > 0 and n_cols > 0 and row_padded + column_padded == values.size
                record["documented_phase_offset_layout"] = {
                    "integration_time_raw": struct.unpack_from("<H", data, 28)[0],
                    "row_coefficient_count": n_rows, "column_coefficient_count": n_cols,
                    "row_values": row_values, "column_values": column_values,
                    "partition_matches_record_size": bool(partition_valid),
                    "binning_and_subsampling_raw": list(data[32:40]),
                    "correction_equation_validated": False}
        elif record_type == 0x347:
            if length != 96:
                raise ValueError("Unsupported candidate optical record length")
            values = struct.unpack_from("<14f", data, 40)
            if not all(math.isfinite(x) for x in values):
                raise ValueError("Candidate optical coefficients must be finite")
            record["optical_fields_candidate"] = {
                "grid_raw": list(struct.unpack_from("<2H", data, 24)),
                "float32_values_in_stored_order": list(values),
                "coefficient_semantics_validated": False,
                "note": "Published field order is known; model enum and physical accuracy remain unvalidated"}
            record["documented_geometry"] = {
                "grid": _grid(data, 24), "mode": data[32], "pixel_binning": data[33],
                "camera_model_raw": struct.unpack_from("<I", data, 36)[0],
                "fields": dict(zip(GEOMETRY_FIELDS, values)),
                "field_layout_documented": True, "projection_model_validated": False}
        records.append(record)
        offset += length
    return {"schema_version": 1, "kind": "UNIT_CALIBRATION_CONTAINER_INVENTORY",
            "blob_bytes": len(blob), "blob_sha256": _sha(blob), "record_count": len(records),
            "complete_record_chain": offset == len(blob), "records": records,
            "header_text": {"firmware": _text(blob[48:64]), "unit_field": _text(blob[176:208]),
                            "sensor_field": _text(blob[208:240])},
            "schema_source": SCHEMA_SOURCE, "schema_source_sha256": SCHEMA_SOURCE_SHA256,
            "factory_corrections_decoded": False, "calibrated_depth_available": False,
            "assumptions": ["Named field layouts follow the published CCB types for observed record revisions",
                            "Frequency units are a candidate association with the public acquisition header",
                            "Illumination PNG pixels are not phase offsets or calibrated depth",
                            "Extracted field names do not validate complete correction equations",
                            "No coefficients or calibration values from other cameras are used"]}


def inspect_nvram_capture(capture_directory: str | Path) -> dict:
    """Verify all retained files, require consistent blobs, then inspect one copy."""
    root = Path(capture_directory)
    reader = _CaptureReader(root)
    try:
        manifest_bytes = reader.read("manifest.json", MAX_MANIFEST_BYTES)
        manifest = json.loads(manifest_bytes)
        integrity = inspect_capture(root)
        if not integrity.get("ok") or not integrity.get("file_integrity_verified"):
            raise ValueError("NVRAM capture integrity checks failed")
        if reader.read("manifest.json", MAX_MANIFEST_BYTES) != manifest_bytes:
            raise ValueError("NVRAM manifest changed during inspection")
        if integrity["device"] != manifest["device"] or len(integrity["frames"]) != len(manifest["frames"]):
            raise ValueError("NVRAM manifest identity changed during inspection")
        blobs = []
        for frame, saved in zip(integrity["frames"], manifest["frames"]):
            header = frame.get("header", {})
            if header.get("kind") != "nvram" or not header.get("framed_blob_bounds_valid"):
                raise ValueError("Capture does not contain recognized bounded NVRAM envelopes")
            if frame["file"] != saved["file"] or frame["integrity"]["sha256"] != saved["sha256"]:
                raise ValueError("NVRAM frame identity changed during inspection")
            payload = reader.read(frame["file"], MAX_FRAME_BYTES, frame["integrity"]["bytes"])
            if _sha(payload) != frame["integrity"]["sha256"]:
                raise ValueError("NVRAM payload changed after integrity verification")
            blobs.append(payload[header["blob_offset"]:header["blob_offset"] + header["blob_bytes"]])
        if reader.read("manifest.json", MAX_MANIFEST_BYTES) != manifest_bytes:
            raise ValueError("NVRAM manifest changed while reading blobs")
    finally:
        reader.close()
    if not blobs or len({_sha(blob) for blob in blobs}) != 1:
        raise ValueError("NVRAM reads are missing or disagree")
    report = inspect_unit_blob(blobs[0])
    report["provenance"] = {"manifest_sha256": _sha(manifest_bytes),
                            "device": integrity["device"], "matching_reads": len(blobs)}
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = inspect_nvram_capture(args.capture_directory)
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps({"output": str(args.output), "records": report["record_count"],
                      "factory_corrections_decoded": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
