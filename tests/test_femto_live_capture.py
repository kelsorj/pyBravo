"""Compile and exercise the bounded native capture core without camera access."""

import shutil
import struct
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def live_core_binary(tmp_path_factory):
    compiler = shutil.which("clang++") or shutil.which("c++") or shutil.which("g++")
    if compiler is None:
        pytest.skip("Capture core tests require a C++17 compiler")
    root = Path(__file__).resolve().parents[1]
    binary = tmp_path_factory.mktemp("live-capture-core") / "core_test"
    result = subprocess.run(
        [compiler, "-std=c++17", "-O1", "-Wall", "-Wextra", "-Werror", "-pthread",
         "-I", str(root / "experimental/femto_macos"),
         str(root / "tests/fixtures/femto_live_core_test.cpp"), "-o", str(binary)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return binary


def test_wire_header_matches_python_little_endian_reader(live_core_binary):
    result = subprocess.run([str(live_core_binary), "wire"], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout) == 64
    assert struct.unpack("<8sIIIIIIQQQQ", result.stdout) == (
        b"FBLIVE01", 2, 3, 640, 480, 5, 0, 0x1122334455667788,
        0x1020304050607080, 0x2233445566778899, 0x33445566778899AA,
    )


@pytest.mark.parametrize("scenario", [
    "bounded", "oldest", "stop", "failure", "missing_stream_stale",
    "invalid_kind", "empty", "oversized", "hello", "payload_limit",
    "mode_nfov", "mode_wide", "mode_invalid", "mode_profiles",
])
def test_native_latest_frame_queue_invariants(live_core_binary, scenario):
    result = subprocess.run([str(live_core_binary), scenario], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_privileged_sdk_startup_selects_trusted_directory_before_sdk_calls():
    # This guard surrounds the hardware SDK and cannot be exercised through the
    # header-only fixture. Pin its fail-closed ordering in the privileged entry.
    root = Path(__file__).resolve().parents[1]
    source = (root / "experimental/femto_macos/femto_live_capture.cpp").read_text()
    main = source[source.index("int main("):]
    guard = main.index('if (::chdir("/") != 0) throw std::runtime_error(')
    assert guard < main.index("parse(argc, argv)")
    assert guard < main.index("ob::Logger::setLogSeverity")
    assert guard < main.index("ob::Platform::getInstance")


def test_usb_platform_lifetime_encloses_endpoint_destruction_and_error_cleanup():
    # The SDK ports keep raw libusb references. C++ destroys locals in reverse
    # declaration order, so the platform must be outside the try and declared
    # before the endpoints; otherwise cleanup can access a released context.
    root = Path(__file__).resolve().parents[1]
    source = (root / "experimental/femto_macos/femto_live_capture.cpp").read_text()
    main = source[source.index("int main("):]
    platform = main.index("std::shared_ptr<ob::Platform> platform;")
    endpoints = main.index("std::array<Endpoint, 2> endpoints;")
    assert platform < endpoints < main.index("try {")
    assert main.index("platform = ob::Platform::getInstance();") < main.index("stopAllStream()")
