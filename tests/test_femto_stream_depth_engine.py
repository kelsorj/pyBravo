"""Persistent depth wire protocol against a synthetic ABI plugin, never Docker."""

import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Persistent helper uses POSIX dlopen")
RAW_BYTES = 640 * 576 * 2 * 9
IMAGE_BYTES = 640 * 576 * 2
READY = struct.Struct("<4sIIIIIIIII")
ACK = struct.Struct("<4sIQI")
RESPONSE = struct.Struct("<4sIQIIIf")


@pytest.fixture(scope="module")
def stream_engine_binaries(tmp_path_factory):
    compiler = shutil.which("clang++") or shutil.which("c++") or shutil.which("g++")
    if compiler is None:
        pytest.skip("Synthetic plugin tests require a C++17 compiler")
    root = Path(__file__).resolve().parents[1]
    build = tmp_path_factory.mktemp("fake-stream-plugin")
    fixtures = root / "tests/fixtures"
    shutil.copyfile(fixtures / "femto_depth_fake_api.h", build / "k4aplugin.h")
    binary, plugin = build / "stream_engine", build / "plugin.so"
    common = [compiler, "-std=c++17", "-O1", "-Wall", "-Wextra", "-Werror", "-I", str(build)]
    dl_flags = [] if sys.platform == "darwin" else ["-ldl"]
    result = subprocess.run(common + [str(root / "experimental/femto_macos/stream_depth_engine.cpp"),
                                     "-o", str(binary)] + dl_flags, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    shared_flags = ["-dynamiclib"] if sys.platform == "darwin" else ["-shared", "-fPIC"]
    result = subprocess.run(common + shared_flags + [str(fixtures / "femto_depth_fake_plugin.cpp"), "-o", str(plugin)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return binary, plugin


def request(sequence=1, *, magic=b"FDI2", size=RAW_BYTES, raw_size=None, sensor=30.0, laser=31.0, encoding=0):
    return struct.pack("<4sIIQffI", magic, size, size if raw_size is None else raw_size,
                       sequence, sensor, laser, encoding)


def run_stream(binaries, tmp_path, data, *, mode="", calibration=b"FAKE", depth_mode=None):
    binary, plugin = binaries
    source = tmp_path / "calibration.bin"
    source.write_bytes(calibration)
    env = {**os.environ, "FAKE_DEPTH_PLUGIN_MODE": mode,
           "FAKE_DEPTH_DESTROY_LOG": str(tmp_path / "destroy.log"),
           "FAKE_DEPTH_LIFECYCLE_LOG": str(tmp_path / "lifecycle.log"),
           "FAKE_DEPTH_EXPECT_MODE": "7" if depth_mode == "wfov-binned" else "4"}
    arguments = [str(binary), str(plugin), str(source)] + ([] if depth_mode is None else [depth_mode])
    return subprocess.run(arguments, input=data, capture_output=True, env=env, timeout=15)


def assert_ready(output, *, wide=False):
    ready = READY.unpack_from(output)
    expected = (7, 512, 512, 512 * 512 * 4) if wide else (4, 640, 576, 640 * 576 * 4)
    assert ready[:5] == (b"FDY3", 3, 2, 1, 3)
    assert ready[5:9] == expected
    assert ready[9] in (0, 1)
    return ready


def assert_acks(output, offset, sequence, encoded_bytes):
    assert ACK.unpack_from(output, offset) == (b"FDA1", 1, sequence, encoded_bytes)
    assert ACK.unpack_from(output, offset + ACK.size) == (b"FDA1", 2, sequence, encoded_bytes)
    return offset + 2 * ACK.size


@pytest.mark.parametrize("wide", [False, True])
def test_multiple_requests_acknowledge_and_return_correlated_planes_in_one_process(stream_engine_binaries, tmp_path, wide):
    width, height = (512, 512) if wide else (640, 576)
    raw_bytes, plane_bytes = width * height * 18, width * height * 2
    sequences = [0x1122334455667788, 2**64 - 1]
    data = b"".join(request(sequence, size=raw_bytes) + bytes(raw_bytes) for sequence in sequences)
    result = run_stream(stream_engine_binaries, tmp_path, data, depth_mode="wfov-binned" if wide else "nfov")
    assert result.returncode == 0, result.stderr
    assert_ready(result.stdout, wide=wide)
    offset = READY.size
    expected = struct.pack("<H", 123) * (width * height) + struct.pack("<H", 789) * (width * height)
    for sequence in sequences:
        offset = assert_acks(result.stdout, offset, sequence, raw_bytes)
        response = RESPONSE.unpack_from(result.stdout, offset)
        assert response[:6] == (b"FDO1", 2 * plane_bytes, sequence, width, height, 0)
        offset += RESPONSE.size
        assert result.stdout[offset:offset + 2 * plane_bytes] == expected
        offset += 2 * plane_bytes
    assert offset == len(result.stdout)
    assert (tmp_path / "destroy.log").read_text() == "destroyed"
    assert (tmp_path / "lifecycle.log").read_text().splitlines() == ["initialize", "process", "process", "destroy"]
    assert b"frame=1234605616436508552 header_received" in result.stderr
    assert b"frame=1234605616436508552 input_received" in result.stderr
    assert b"frame=18446744073709551615 response_sent" in result.stderr


def test_plugin_stdout_diagnostics_do_not_corrupt_protocol(stream_engine_binaries, tmp_path):
    result = run_stream(stream_engine_binaries, tmp_path, request() + bytes(RAW_BYTES), mode="stdout-noise")
    assert result.returncode == 0, result.stderr
    assert_ready(result.stdout)
    assert_acks(result.stdout, READY.size, 1, RAW_BYTES)
    assert len(result.stdout) == READY.size + 2 * ACK.size + RESPONSE.size + 2 * IMAGE_BYTES
    assert b"synthetic plugin: initialize" in result.stderr
    assert b"synthetic plugin: process" in result.stderr
    assert b"synthetic plugin: destroy" in result.stderr


def test_clean_eof_returns_only_ready_and_destroys_context(stream_engine_binaries, tmp_path):
    result = run_stream(stream_engine_binaries, tmp_path, b"")
    assert result.returncode == 0, result.stderr
    assert len(result.stdout) == READY.size
    assert (tmp_path / "destroy.log").read_text() == "destroyed"


@pytest.mark.parametrize(("data", "message", "acks"), [
    (b"F", b"Truncated input", 0),
    (request() + b"partial raw", b"Truncated input", 1),
    (request(magic=b"FAKE"), b"Unsupported request", 0),
    (request(size=0), b"input size", 0),
    (request(size=RAW_BYTES + 1), b"input size", 0),
    (request(size=RAW_BYTES - 1, raw_size=RAW_BYTES), b"encoded size", 0),
    (request(encoding=2), b"input encoding", 0),
    (request(sensor=float("nan")), b"Invalid sensor temperatures", 0),
    (request(sensor=-50.01), b"Invalid sensor temperatures", 0),
    (request(laser=150.01), b"Invalid sensor temperatures", 0),
    (request(laser=float("inf")), b"Invalid sensor temperatures", 0),
])
def test_bad_request_exits_without_any_depth_payload(stream_engine_binaries, tmp_path, data, message, acks):
    result = run_stream(stream_engine_binaries, tmp_path, data)
    assert result.returncode == 1
    assert message in result.stderr
    assert len(result.stdout) == READY.size + acks * ACK.size
    assert (tmp_path / "destroy.log").exists()
    assert "process" not in (tmp_path / "lifecycle.log").read_text().splitlines()


@pytest.mark.parametrize(("mode", "destroyed"), [
    ("registration-fails", False), ("wrong-version", False), ("missing-process", False),
    ("initialize-error", True), ("null-context", False), ("short-output", True), ("huge-output", True),
])
def test_startup_failure_never_announces_readiness(stream_engine_binaries, tmp_path, mode, destroyed):
    result = run_stream(stream_engine_binaries, tmp_path, b"", mode=mode)
    assert result.returncode == 1
    assert result.stdout == b""
    assert (tmp_path / "destroy.log").exists() is destroyed


@pytest.mark.parametrize(("mode", "status"), [("process-error", 206), ("wrong-dimensions", 0xFFFFFFFF)])
def test_processing_failure_reports_status_without_fake_depth(stream_engine_binaries, tmp_path, mode, status):
    result = run_stream(stream_engine_binaries, tmp_path, request(47) + bytes(RAW_BYTES), mode=mode)
    assert result.returncode == 1
    offset = assert_acks(result.stdout, READY.size, 47, RAW_BYTES)
    assert len(result.stdout) == offset + RESPONSE.size
    response = RESPONSE.unpack_from(result.stdout, offset)
    assert response[:3] == (b"FDO1", 0, 47)
    assert response[5] == status
    assert (tmp_path / "destroy.log").read_text() == "destroyed"


@pytest.mark.parametrize("size", [0, 8 * 1024 * 1024 + 1])
def test_calibration_size_is_checked_before_initialization(stream_engine_binaries, tmp_path, size):
    result = run_stream(stream_engine_binaries, tmp_path, b"", calibration=bytes(size))
    assert result.returncode == 1
    assert result.stdout == b""
    assert b"Calibration file" in result.stderr
    assert not (tmp_path / "destroy.log").exists()


@pytest.mark.parametrize(("selected", "wrong_size"), [("nfov", 512 * 512 * 9 * 2), ("wfov-binned", RAW_BYTES)])
def test_other_mode_payload_is_rejected_before_processing(stream_engine_binaries, tmp_path, selected, wrong_size):
    result = run_stream(stream_engine_binaries, tmp_path, request(size=wrong_size), depth_mode=selected)
    assert result.returncode == 1
    assert b"input size" in result.stderr
    assert len(result.stdout) == READY.size
    assert (tmp_path / "lifecycle.log").read_text().splitlines() == ["initialize", "destroy"]


@pytest.mark.parametrize("selected", ["wide", "wfov", "7", "", "WFOV-BINNED"])
def test_unknown_modes_fail_before_plugin_initialization(stream_engine_binaries, tmp_path, selected):
    result = run_stream(stream_engine_binaries, tmp_path, b"", depth_mode=selected)
    assert result.returncode != 0
    assert result.stdout == b""
    assert not (tmp_path / "lifecycle.log").exists()


def test_header_acknowledgment_arrives_before_body_is_sent(stream_engine_binaries, tmp_path):
    import select
    binary, plugin = stream_engine_binaries
    calibration = tmp_path / "calibration.bin"
    calibration.write_bytes(b"FAKE")
    process = subprocess.Popen([str(binary), str(plugin), str(calibration)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    try:
        assert select.select([process.stdout], [], [], 3)[0]
        assert_ready(process.stdout.read(READY.size))
        process.stdin.write(request(77))
        process.stdin.flush()
        assert select.select([process.stdout], [], [], 3)[0]
        assert ACK.unpack(process.stdout.read(ACK.size)) == (b"FDA1", 1, 77, RAW_BYTES)
        assert not select.select([process.stdout], [], [], .05)[0]
        process.stdin.close()
        process.stdin = None
        stdout, stderr = process.communicate(timeout=3)
        assert process.returncode == 1 and stdout == b""
        assert b"Truncated input" in stderr
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
