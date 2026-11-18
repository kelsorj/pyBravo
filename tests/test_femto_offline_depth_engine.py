"""Exercise the file adapter with an isolated fake plugin; no camera or Docker.

The synthetic API fixture tests adapter behavior, not vendor ABI compatibility.
The real plugin integration is a separate offline hardware-data experiment.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Offline helper uses POSIX dlopen")
FRAME_BYTES = 640 * 576 * 2 * 9
IMAGE_BYTES = 640 * 576 * 2


@pytest.fixture(scope="module")
def offline_engine_binaries(tmp_path_factory):
    compiler = shutil.which("clang++") or shutil.which("c++") or shutil.which("g++")
    if not compiler:
        pytest.skip("Synthetic plugin tests require a C++17 compiler")
    root = Path(__file__).resolve().parents[1]
    build = tmp_path_factory.mktemp("fake-depth-plugin")
    fixture = root / "tests" / "fixtures"
    shutil.copyfile(fixture / "femto_depth_fake_api.h", build / "k4aplugin.h")
    executable = build / "offline_depth_engine"
    plugin = build / "fake_plugin.so"
    common = [compiler, "-std=c++17", "-O1", "-I", str(build), "-Wall", "-Wextra", "-Werror"]
    adapter_command = common + [str(root / "experimental/femto_macos/offline_depth_engine.cpp"), "-o", str(executable)]
    if sys.platform != "darwin":
        adapter_command.append("-ldl")
    compiled = subprocess.run(adapter_command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stderr
    shared_flags = ["-dynamiclib"] if sys.platform == "darwin" else ["-shared", "-fPIC"]
    compiled = subprocess.run(common + shared_flags + [str(fixture / "femto_depth_fake_plugin.cpp"), "-o", str(plugin)],
                              capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stderr
    return executable, plugin


@pytest.fixture
def engine_input(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    (source / "calibration.bin").write_bytes(b"FAKE")
    (source / "frame.bin").write_bytes(bytes(FRAME_BYTES))
    (source / "frames.tsv").write_text("frame.bin\t30\t31\n")
    return source


def run_engine(binaries, source, tmp_path, *, mode="", output_type="z", library=None):
    executable, plugin = binaries
    output = tmp_path / "output"
    env = {**os.environ, "FAKE_DEPTH_PLUGIN_MODE": mode,
           "FAKE_DEPTH_DESTROY_LOG": str(tmp_path / "destroy.log")}
    result = subprocess.run([str(executable), str(library or plugin), str(source), str(output), output_type],
                            env=env, capture_output=True, text=True, timeout=15)
    return result, output


@pytest.mark.parametrize(("output_type", "sample"), [("z", 123), ("radial", 456)])
def test_writes_correct_depth_and_amplitude_planes(offline_engine_binaries, engine_input, tmp_path, output_type, sample):
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path, output_type=output_type)
    assert result.returncode == 0, result.stderr
    assert (output / f"frame.bin.{output_type}.u16").read_bytes() == sample.to_bytes(2, sys.byteorder) * (640 * 576)
    assert (output / "frame.bin.ab.u16").read_bytes() == (789).to_bytes(2, sys.byteorder) * (640 * 576)
    assert json.loads(result.stdout.splitlines()[-1]) == {"stage": "complete", "frames": 1}
    assert (tmp_path / "destroy.log").read_text() == "destroyed"


@pytest.mark.parametrize(("output_type", "sample"), [("z", 123), ("radial", 456)])
def test_wide_mode_replay_uses_wide_engine_and_output_dimensions(
        offline_engine_binaries, engine_input, tmp_path, output_type, sample):
    executable, plugin = offline_engine_binaries
    (engine_input / "frame.bin").write_bytes(bytes(512 * 512 * 2 * 9))
    output = tmp_path / "wide-output"
    result = subprocess.run([str(executable), str(plugin), str(engine_input), str(output),
                             output_type, "wfov-binned"], capture_output=True, text=True,
                            timeout=15, env={**os.environ, "FAKE_DEPTH_EXPECT_MODE": "7"})
    assert result.returncode == 0, result.stderr
    assert (output / f"frame.bin.{output_type}.u16").read_bytes() == sample.to_bytes(2, sys.byteorder) * (512 * 512)
    assert (output / "frame.bin.ab.u16").read_bytes() == (789).to_bytes(2, sys.byteorder) * (512 * 512)


def test_offline_replay_rejects_unknown_mode_before_creating_output(offline_engine_binaries, engine_input, tmp_path):
    executable, plugin = offline_engine_binaries
    output = tmp_path / "invalid-mode"
    result = subprocess.run([str(executable), str(plugin), str(engine_input), str(output), "z", "wide-ish"],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert "Unsupported depth mode" in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(("mode", "message", "destroyed"), [
    ("registration-fails", "Plugin registration failed", False),
    ("wrong-version", "Unsupported or incomplete plugin ABI", False),
    ("missing-process", "Unsupported or incomplete plugin ABI", False),
    ("initialize-error", "Engine initialization failed", True),
    ("null-context", "Engine initialization failed", False),
    ("short-output", "Unexpected output buffer size", True),
    ("huge-output", "Unexpected output buffer size", True),
    ("process-error", "Engine processing failed", True),
    ("wrong-dimensions", "unexpected image size", True),
])
def test_plugin_failures_never_produce_depth(offline_engine_binaries, engine_input, tmp_path, mode, message, destroyed):
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path, mode=mode)
    assert result.returncode == 1
    assert message in result.stderr
    assert list(output.glob("*.u16")) == []
    assert (tmp_path / "destroy.log").exists() is destroyed


@pytest.mark.parametrize("size", [0, 1, FRAME_BYTES - 2, FRAME_BYTES + 2])
def test_refuses_empty_truncated_or_oversized_prepared_frames(offline_engine_binaries, engine_input, tmp_path, size):
    (engine_input / "frame.bin").write_bytes(bytes(size))
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert list(output.glob("*.u16")) == []
    assert (tmp_path / "destroy.log").exists()


@pytest.mark.parametrize("content", ["", "frame.bin\t30\n", "../frame.bin\t30\t31\n", "frame.bin\t151\t31\n",
                                     "frame.bin\t30\t-51\n", "frame.bin\tnan\t31\n", "frame.bin\t30\tinf\n"])
def test_refuses_invalid_frame_lists(offline_engine_binaries, engine_input, tmp_path, content):
    (engine_input / "frames.tsv").write_text(content)
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert list(output.glob("*.u16")) == []


def test_truncated_last_row_is_not_silently_accepted(offline_engine_binaries, engine_input, tmp_path):
    (engine_input / "frames.tsv").write_text("frame.bin\t30\t31\nsecond.bin\t30")
    result, _ = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert '"stage":"complete"' not in result.stdout


def test_duplicate_input_name_does_not_replace_outputs(offline_engine_binaries, engine_input, tmp_path):
    (engine_input / "frames.tsv").write_text("frame.bin 30 31\nframe.bin 30 31\n")
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert "Refusing to replace output" in result.stderr
    assert (output / "frame.bin.z.u16").stat().st_size == IMAGE_BYTES


def test_existing_output_directory_is_preserved(offline_engine_binaries, engine_input, tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "keep.txt").write_text("keep")
    result, _ = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert (output / "keep.txt").read_text() == "keep"
    assert list(output.iterdir()) == [output / "keep.txt"]


def test_missing_library_fails_without_outputs(offline_engine_binaries, engine_input, tmp_path):
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path, library=tmp_path / "absent.so")
    assert result.returncode == 1
    assert list(output.iterdir()) == []


@pytest.mark.parametrize("size", [0, 8 * 1024 * 1024 + 1])
def test_calibration_input_is_bounded_before_plugin_load(offline_engine_binaries, engine_input, tmp_path, size):
    (engine_input / "calibration.bin").write_bytes(bytes(size))
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert "larger than allowed" in result.stderr
    assert list(output.iterdir()) == []
    assert not (tmp_path / "destroy.log").exists()


def test_missing_frame_list_cleans_up_initialized_engine(offline_engine_binaries, engine_input, tmp_path):
    (engine_input / "frames.tsv").unlink()
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path)
    assert result.returncode == 1
    assert "Frame list missing" in result.stderr
    assert list(output.iterdir()) == []
    assert (tmp_path / "destroy.log").read_text() == "destroyed"


def test_unsupported_output_type_does_not_create_directory(offline_engine_binaries, engine_input, tmp_path):
    result, output = run_engine(offline_engine_binaries, engine_input, tmp_path, output_type="guess")
    assert result.returncode == 1
    assert not output.exists()
