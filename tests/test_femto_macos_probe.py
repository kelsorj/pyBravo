"""Hardware-free regression checks for the experimental native raw recorder.

Only the small SDK-independent core is compiled here. These tests neither
download the SDK nor enumerate/open cameras, and they also run on Linux.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="The experimental recorder's POSIX file helpers require macOS or Linux"
)


@pytest.fixture(scope="module")
def femto_core_test_binary(tmp_path_factory):
    compiler = shutil.which("clang++") or shutil.which("c++") or shutil.which("g++")
    if compiler is None:
        pytest.skip("The hardware-free native recorder tests need a C++17 compiler")

    source_dir = Path(__file__).resolve().parents[1] / "experimental" / "femto_macos"
    executable = tmp_path_factory.mktemp("femto-core") / (
        "femto_probe_core_tests.exe" if os.name == "nt" else "femto_probe_core_tests"
    )
    result = subprocess.run(
        [
            compiler,
            "-std=c++17",
            "-O2",
            "-DNDEBUG",
            "-pthread",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(source_dir / "probe_core_tests.cpp"),
            "-o",
            str(executable),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return executable


def test_raw_recorder_core_refuses_ambiguous_and_unsafe_captures(femto_core_test_binary):
    result = subprocess.run(
        [str(femto_core_test_binary)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "All raw-recorder core tests passed" in result.stdout


@pytest.fixture(scope="module")
def encoded_descriptor_fixtures(femto_core_test_binary):
    result = subprocess.run(
        [str(femto_core_test_binary), "--json-fixtures"],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    # Strict decoding and an independent JSON implementation verify that the
    # manifest stays readable; C++ string comparisons alone cannot establish it.
    return json.loads(result.stdout.decode("utf-8", errors="strict"))


def test_unicode_capture_paths_and_descriptors_round_trip(encoded_descriptor_fixtures):
    assert encoded_descriptor_fixtures["path"] == "/captures/café/液体/🧪/e\u0301"
    assert encoded_descriptor_fixtures["descriptor"] == 'Bolt "é" — 温度 🔬'


def test_invalid_descriptor_bytes_produce_valid_json(encoded_descriptor_fixtures):
    assert encoded_descriptor_fixtures["overlong"] == "\u00c0\u0080"
    assert encoded_descriptor_fixtures["surrogate"] == "\u00ed\u00a0\u0080"
    assert encoded_descriptor_fixtures["out_of_range"] == "\u00f4\u0090\u0080\u0080"
    assert encoded_descriptor_fixtures["truncated"] == "\u00e2\u0082"


# This is the exclusion body in the pinned, published transport source. The
# fixture includes unrelated macOS and non-macOS code so an overbroad rewrite
# cannot accidentally pass by merely removing every platform guard.
_BOLT_EXCLUSION = """        // filter out Femto Bolt device
        if((desc.idProduct == 0x066B) && (desc.idVendor = ORBBEC_DEVICE_VID)) {
            LOG_WARN("Femto Bolt is unavailable on macOS duo to Depth Engine");
            continue;
        }
"""
_SOURCE_PREFIX = """// Synthetic surrounding code: no SDK or camera needed.
        if(!isSupportedDevice(desc.idVendor, desc.idProduct)) {
            continue;
        }
#if defined(OS_MACOS)
"""
_SOURCE_SUFFIX = """#else
        auto path = getDevicePath(device);
        if(found) {
            continue;
        }
#endif
        libusb_device_handle *handle = nullptr;
#if defined(OS_MACOS)
        preserveOtherMacBehavior();
#endif
"""


@pytest.fixture(scope="module")
def transport_generator():
    root = Path(__file__).resolve().parents[1]
    local_cmake = root / ".venv" / "bin" / "cmake"
    cmake = str(local_cmake) if local_cmake.is_file() else shutil.which("cmake")
    if cmake is None:
        pytest.skip("The isolated transport-source generator tests require CMake")
    helper = root / "experimental" / "femto_macos" / "prepare_transport.cmake"

    def generate(source, destination):
        return subprocess.run(
            [
                cmake,
                f"-DFEMTO_TRANSPORT_INPUT={source}",
                f"-DFEMTO_TRANSPORT_OUTPUT={destination}",
                "-P",
                str(helper),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    return generate


def test_raw_transport_generation_removes_only_bolt_exclusion_and_preserves_sdk(transport_generator, tmp_path):
    source = tmp_path / "original SDK source.cpp"
    destination = tmp_path / "private build" / "generated.cpp"
    original = _SOURCE_PREFIX + _BOLT_EXCLUSION + _SOURCE_SUFFIX
    source.write_text(original)

    result = transport_generator(source, destination)

    assert result.returncode == 0, result.stdout + result.stderr
    assert source.read_text() == original
    assert destination.read_text() == (
        _SOURCE_PREFIX
        + "        // pyBravo experimental raw-only transport: enumerate Bolt without a depth engine.\n"
        + _SOURCE_SUFFIX
    )


@pytest.mark.parametrize(
    "source_contents",
    [
        _SOURCE_PREFIX + _SOURCE_SUFFIX,
        _SOURCE_PREFIX + _BOLT_EXCLUSION.replace("0x066B", "0x066C") + _SOURCE_SUFFIX,
        _SOURCE_PREFIX + _BOLT_EXCLUSION + _BOLT_EXCLUSION + _SOURCE_SUFFIX,
    ],
    ids=["missing-exclusion", "changed-product-filter", "ambiguous-duplicate-exclusion"],
)
def test_transport_generator_refuses_source_drift_without_replacing_existing_output(
    transport_generator, tmp_path, source_contents
):
    source = tmp_path / "source.cpp"
    destination = tmp_path / "generated.cpp"
    source.write_text(source_contents)
    destination.write_text("previous generated source remains intact\n")

    result = transport_generator(source, destination)

    assert result.returncode != 0
    assert source.read_text() == source_contents
    assert destination.read_text() == "previous generated source remains intact\n"


def test_transport_generator_refuses_to_overwrite_the_sdk_input(transport_generator, tmp_path):
    source = tmp_path / "source.cpp"
    original = _SOURCE_PREFIX + _BOLT_EXCLUSION + _SOURCE_SUFFIX
    source.write_text(original)

    result = transport_generator(source, source)

    assert result.returncode != 0
    assert "must not overwrite SDK source" in result.stdout + result.stderr
    assert source.read_text() == original
