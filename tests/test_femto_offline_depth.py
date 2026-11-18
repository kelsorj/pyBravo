"""Verify local conversion orchestration without a container or camera."""

import hashlib
import json
import struct
import subprocess
from pathlib import Path

import numpy as np
import pytest

from experimental.femto_macos import offline_depth
from experimental.femto_macos.acquisition_decode import TRANSPORT_BYTES


def write_capture(directory, kind, payloads, *, serial="SYNTHETIC-BOLT"):
    directory.mkdir()
    frames = []
    for index, payload in enumerate(payloads):
        name = f"frame{index}.bin"
        (directory / name).write_bytes(payload)
        frames.append({"file": name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                       "metadata_bytes": 0, "metadata_file": None, "metadata_sha256": None})
    manifest = {"schema_version": 1, "data_kind": "RAW_NOT_DEPTH", "capture_kind": kind,
                "complete": True, "requested_frames": len(frames), "received_frames": len(frames),
                "device": {"serial": serial, "vendor_id": 0x2BC5, "product_id": 0x066B},
                "frames": frames}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def raw_payload():
    header = bytearray(160)
    struct.pack_into("<HH", header, 0, 0x5931, 2)
    struct.pack_into("<HHHH", header, 8, 42, 0, 640, 576)
    struct.pack_into("<H", header, 22, 11)
    struct.pack_into("<H", header, 56, 1649)
    struct.pack_into("<H", header, 96, 4)
    struct.pack_into("<H", header, 98, (8 << 6) | (2 << 12))
    struct.pack_into("<H", header, 106, 19800)
    struct.pack_into("<i", header, 128, 31500)
    payload = bytearray(TRANSPORT_BYTES)
    payload[:320:2] = header
    return bytes(payload)


@pytest.fixture
def saved_captures(tmp_path):
    raw = write_capture(tmp_path / "raw", "raw_transport", [raw_payload()])
    nvram_frame = struct.pack("<QHQHHI", 1, 0, 100, 1024, 512, 4) + b"FAKE"
    nvram = write_capture(tmp_path / "nvram", "opaque_nvram_transport", [nvram_frame, nvram_frame])
    return raw, nvram


def update_manifest(directory, modify):
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text())
    modify(manifest)
    path.write_text(json.dumps(manifest))


def test_prepare_uses_same_unit_blob_and_records_hashes_and_source_mask(saved_captures, tmp_path):
    raw, nvram = saved_captures
    output = tmp_path / "prepared"
    report = offline_depth.prepare_capture(raw, nvram, output)

    assert (output / "calibration.bin").read_bytes() == b"FAKE"
    assert (output / "frame_000000.bin").stat().st_size == 640 * 576 * 2 * 9
    assert report["factory_calibration_from_same_camera"] is True
    assert report["calibration_blob_sha256"] == hashlib.sha256(b"FAKE").hexdigest()
    assert report["frames"][0]["source_sha256"] == hashlib.sha256(raw_payload()).hexdigest()
    assert report["frames"][0]["prepared_sha256"] == hashlib.sha256((output / "frame_000000.bin").read_bytes()).hexdigest()
    mask = np.load(output / "source_pixel_mask.npy", allow_pickle=False)
    assert mask.shape == (576, 640)
    assert mask.dtype == bool
    assert int(mask.sum()) == 640 * 576 - 160
    assert (output / "frames.tsv").read_text().split()[2] == "31.5"


@pytest.mark.parametrize("serial", ["DIFFERENT-CAMERA", "", "   ", None])
def test_other_or_unidentified_camera_calibration_is_refused(saved_captures, tmp_path, serial):
    raw, nvram = saved_captures
    update_manifest(nvram, lambda m: m["device"].update(serial=serial))
    with pytest.raises(ValueError, match="same camera"):
        offline_depth.prepare_capture(raw, nvram, tmp_path / "prepared")
    assert not (tmp_path / "prepared").exists()


def test_matching_non_bolt_identity_is_not_supported(saved_captures, tmp_path):
    raw, nvram = saved_captures
    update_manifest(raw, lambda m: m["device"].update(product_id=1234))
    update_manifest(nvram, lambda m: m["device"].update(product_id=1234))
    with pytest.raises(ValueError, match="Femto Bolt"):
        offline_depth.prepare_capture(raw, nvram, tmp_path / "prepared")


def test_incomplete_capture_is_not_usable_calibration_evidence(saved_captures, tmp_path):
    raw, nvram = saved_captures
    update_manifest(raw, lambda m: m.update(complete=False))
    with pytest.raises(ValueError, match="complete verified"):
        offline_depth.prepare_capture(raw, nvram, tmp_path / "prepared")


def test_hash_mismatch_is_rejected_before_preparing_vendor_inputs(saved_captures, tmp_path):
    raw, nvram = saved_captures
    frame = bytearray((raw / "frame0.bin").read_bytes())
    frame[500] = 1
    (raw / "frame0.bin").write_bytes(frame)
    with pytest.raises(ValueError, match="verified"):
        offline_depth.prepare_capture(raw, nvram, tmp_path / "prepared")


def test_disagreeing_but_individually_verified_nvram_reads_are_refused(saved_captures, tmp_path):
    raw, nvram = saved_captures
    payload = (nvram / "frame1.bin").read_bytes()[:-4] + b"OTHER"[:4]
    (nvram / "frame1.bin").write_bytes(payload)
    update_manifest(nvram, lambda m: m["frames"][1].update(sha256=hashlib.sha256(payload).hexdigest()))
    with pytest.raises(ValueError, match="blobs disagree"):
        offline_depth.prepare_capture(raw, nvram, tmp_path / "prepared")


@pytest.mark.parametrize("temperatures", [
    {"sensor_temperature_c": 30, "laser_temperature_c": 31, "sensor_adc_overrun": True},
    {"sensor_temperature_c": float("nan"), "laser_temperature_c": 31, "sensor_adc_overrun": False},
    {"sensor_temperature_c": 30, "laser_temperature_c": 151, "sensor_adc_overrun": False},
])
def test_invalid_temperature_metadata_never_reaches_engine(saved_captures, tmp_path, monkeypatch, temperatures):
    monkeypatch.setattr(offline_depth, "inspect_acquisition", lambda _: {"sdk_temperature_inputs": temperatures})
    with pytest.raises(ValueError, match="temperatures"):
        offline_depth.prepare_capture(*saved_captures, tmp_path / "prepared")


@pytest.fixture
def docker_fake(tmp_path, monkeypatch):
    sdk = tmp_path / "sdk"
    engine = sdk / "extensions/depthengine/linux_arm64/libdepthengine.so.2.0"
    header = sdk / "src/device/femtobolt/rawphase/depthengine/k4aplugin.h"
    engine.parent.mkdir(parents=True)
    header.parent.mkdir(parents=True)
    engine.write_bytes(b"FAKE-NOT-EXECUTABLE")
    header.write_text("// test-only")
    monkeypatch.setattr(offline_depth.shutil, "which", lambda _: "/fake/docker")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    state = {"calls": [], "environments": [], "host_arch": "aarch64", "failure": None,
             "short_output": False, "incomplete": False, "endpoint": "unix:///tmp/synthetic-docker.sock"}

    def run(arguments, **kwargs):
        state["calls"].append(arguments)
        state["environments"].append(kwargs.get("env"))
        assert kwargs.get("shell", False) is False
        stdout, stderr, code = "", "", 0
        if arguments[1:3] == ["context", "inspect"]:
            stdout = state["endpoint"] + "\n"
        elif arguments[1] == "info":
            stdout = json.dumps({"OSType": "linux", "Architecture": state["host_arch"]})
        elif arguments[1:3] == ["image", "inspect"]:
            stdout = json.dumps([{"Id": "sha256:SYNTHETIC-IMAGE"}])
        elif arguments[1] == "exec" and "/work/offline_depth_engine" == arguments[3]:
            if state["failure"] == "timeout":
                raise subprocess.TimeoutExpired(arguments, kwargs["timeout"])
            if state["failure"] == "process":
                code, stderr = 1, "synthetic engine failure"
            else:
                stdout = json.dumps({"stage": "complete", "frames": 0 if state["incomplete"] else 1}) + "\n"
        elif arguments[1] == "cp" and ":/work/" in arguments[2]:
            kind = arguments[2].rsplit("/", 1)[-1]
            destination = Path(arguments[3])
            destination.mkdir()
            values = np.full((576, 640), 300 if kind == "z" else 350, dtype="<u2")
            values[0, 0 if kind == "z" else 1] = 0
            data = values.tobytes()
            if state["short_output"]:
                data = data[:-2]
            (destination / f"frame_000000.bin.{kind}.u16").write_bytes(data)
            (destination / "frame_000000.bin.ab.u16").write_bytes(np.full((576, 640), 77, dtype="<u2").tobytes())
        return subprocess.CompletedProcess(arguments, code, stdout, stderr)

    monkeypatch.setattr(offline_depth.subprocess, "run", run)
    return sdk, state


def test_conversion_uses_isolated_container_and_keeps_metric_output_separate_from_accuracy(saved_captures, docker_fake, tmp_path):
    sdk, state = docker_fake
    output = tmp_path / "converted"
    report = offline_depth.run_conversion(*saved_captures, output, sdk)

    assert report["metric_depth_available"] is True
    assert report["independent_accuracy_validated"] is False
    assert report["native_macos_depth_engine"] is False
    assert report["production_calibration_written"] is False
    assert report["docker_image_id"] == "sha256:SYNTHETIC-IMAGE"
    assert report["frames"][0]["valid_fraction"] == pytest.approx((640 * 576 - 162) / (640 * 576))
    archive = np.load(output / "frame_000000.bin.npz", allow_pickle=False)
    assert archive["z_mm"][10, 10] == 300
    assert archive["radial_mm"][10, 10] == 350
    assert archive["amplitude"][10, 10] == 77
    assert not archive["valid"][0, :2].any()
    assert not archive["valid"][-1, -160:].any()
    container_run = next(c for c in state["calls"] if c[1] == "run")
    assert container_run[container_run.index("--network") + 1] == "none"
    assert container_run[container_run.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in container_run
    assert "sha256:SYNTHETIC-IMAGE" in container_run
    assert state["calls"][-1][1:3] == ["rm", "-f"]
    assert all(env["DOCKER_HOST"] == "unix:///tmp/synthetic-docker.sock"
               and "DOCKER_CONTEXT" not in env for env in state["environments"][1:])


@pytest.mark.parametrize(("failure", "exception"), [("process", RuntimeError), ("timeout", subprocess.TimeoutExpired)])
def test_engine_failure_or_timeout_always_removes_private_container(saved_captures, docker_fake, tmp_path, failure, exception):
    sdk, state = docker_fake
    state["failure"] = failure
    with pytest.raises(exception):
        offline_depth.run_conversion(*saved_captures, tmp_path / "converted", sdk)
    assert state["calls"][-1][1:3] == ["rm", "-f"]
    assert not (tmp_path / "converted/depth_report.json").exists()


def test_partial_conversion_confirmation_is_not_success(saved_captures, docker_fake, tmp_path):
    sdk, state = docker_fake
    state["incomplete"] = True
    with pytest.raises(ValueError, match="every frame"):
        offline_depth.run_conversion(*saved_captures, tmp_path / "converted", sdk)
    assert state["calls"][-1][1:3] == ["rm", "-f"]


def test_truncated_engine_output_is_not_reported_as_depth(saved_captures, docker_fake, tmp_path):
    sdk, state = docker_fake
    state["short_output"] = True
    with pytest.raises(ValueError, match="byte count"):
        offline_depth.run_conversion(*saved_captures, tmp_path / "converted", sdk)
    assert not (tmp_path / "converted/depth_report.json").exists()


def test_wrong_docker_architecture_is_refused_before_private_data_is_copied(saved_captures, docker_fake, tmp_path):
    sdk, state = docker_fake
    state["host_arch"] = "x86_64"
    with pytest.raises(ValueError, match="Linux ARM64"):
        offline_depth.run_conversion(*saved_captures, tmp_path / "converted", sdk)
    assert not any(command[1] == "cp" for command in state["calls"])


@pytest.mark.parametrize("endpoint", ["tcp://example.org:2376", "ssh://remote-host", "unix://relative.sock",
                                       "unix:///tmp/socket\nextra", "unix:///tmp/socket\0suffix"])
def test_remote_or_invalid_docker_endpoint_is_refused_before_private_capture_processing(saved_captures, docker_fake, tmp_path, endpoint):
    sdk, state = docker_fake
    state["endpoint"] = endpoint
    with pytest.raises(ValueError, match="local"):
        offline_depth.run_conversion(*saved_captures, tmp_path / "converted", sdk)
    assert not any(command[1] in {"cp", "run", "info"} for command in state["calls"])
    assert not (tmp_path / "converted/inputs").exists()


def test_explicit_context_takes_precedence_then_is_bound_to_its_local_socket(docker_fake, monkeypatch):
    _, state = docker_fake
    monkeypatch.setenv("DOCKER_CONTEXT", "safe-local")
    monkeypatch.setenv("DOCKER_HOST", "tcp://ignored-remote:2376")
    env = offline_depth._local_docker_environment()
    assert state["calls"][0][:4] == ["docker", "context", "inspect", "safe-local"]
    assert env["DOCKER_HOST"] == state["endpoint"]
    assert "DOCKER_CONTEXT" not in env


def test_explicit_local_docker_host_is_pinned_without_context_lookup(docker_fake, monkeypatch):
    _, state = docker_fake
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/explicit.sock")
    env = offline_depth._local_docker_environment()
    assert env["DOCKER_HOST"] == "unix:///tmp/explicit.sock"
    assert state["calls"] == []


def test_remote_docker_host_cannot_be_hidden_by_default_local_context(docker_fake, monkeypatch):
    _, state = docker_fake
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote:2376")
    with pytest.raises(ValueError, match="local"):
        offline_depth._local_docker_environment()
    assert state["calls"] == []
