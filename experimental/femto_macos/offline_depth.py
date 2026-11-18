"""Convert saved Bolt mode-4 captures using the official Linux engine locally.

The camera's own NVRAM is required. Docker supplies Linux/EGL on macOS; this is
not a native replacement engine. No USB access or robot calibration is involved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import numpy as np

from experimental.femto_macos.acquisition_decode import extract_codewords, inspect_acquisition
from experimental.femto_macos.conversion_input import _read_frame, _verified_manifest
from experimental.femto_macos.inspect_capture import parse_nvram_header

HERE = Path(__file__).resolve().parent
DEFAULT_IMAGE = "pybravo-femto-depth:local"


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _local_docker_environment() -> dict[str, str]:
    """Resolve Docker's environment precedence and bind it to a local socket.

    Never send raw camera files or calibration to a remote Docker context.
    Explicitly pin the resolved endpoint for every subsequent invocation.
    """
    environment = dict(os.environ)
    context = environment.get("DOCKER_CONTEXT")
    endpoint = environment.get("DOCKER_HOST") if not context else None
    if not endpoint:
        command = ["docker", "context", "inspect"]
        if context:
            command.append(context)
        command.extend(["--format", "{{.Endpoints.docker.Host}}"])
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        if result.returncode:
            raise ValueError("Cannot resolve the active local Docker endpoint")
        endpoint = result.stdout.strip()
    if not endpoint.startswith("unix:///") or any(c in endpoint for c in "\r\n\x00"):
        raise ValueError("Depth conversion requires a local Docker Unix socket; remote endpoints are refused")
    environment.pop("DOCKER_CONTEXT", None)
    environment["DOCKER_HOST"] = endpoint
    return environment


def prepare_capture(capture_dir: str | Path, nvram_dir: str | Path, output_dir: str | Path) -> dict:
    """Verify device identity and hashes, then reproduce the SDK input adapter."""
    capture, nvram = Path(capture_dir).resolve(strict=True), Path(nvram_dir).resolve(strict=True)
    manifest, original = _verified_manifest(capture, "raw_transport")
    calibration, calibration_original = _verified_manifest(nvram, "opaque_nvram_transport")
    device, calibration_device = manifest["device"], calibration["device"]
    if not isinstance(device, dict) or not isinstance(calibration_device, dict):
        raise ValueError("Both captures must identify the camera")
    serial = device.get("serial")
    if not isinstance(serial, str) or not serial.strip() or any(
            device.get(key) != calibration_device.get(key) for key in ("serial", "vendor_id", "product_id")):
        raise ValueError("Raw capture and calibration must identify the same camera")
    if (device.get("vendor_id"), device.get("product_id")) != (0x2BC5, 0x066B):
        raise ValueError("Only the observed Femto Bolt device is supported")
    if not 1 <= len(manifest["frames"]) <= 120:
        raise ValueError("Expected one to 120 saved frames")
    blobs = []
    for frame in calibration["frames"]:
        raw = _read_frame(nvram, frame)
        header = parse_nvram_header(raw)
        blobs.append(raw[header["blob_offset"]:header["blob_offset"] + header["blob_bytes"]])
    if not blobs or len({_hash(blob) for blob in blobs}) != 1:
        raise ValueError("Repeated camera calibration blobs disagree")
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    (output / "calibration.bin").write_bytes(blobs[0])
    frames, rows = [], []
    for index, frame in enumerate(manifest["frames"]):
        raw = _read_frame(capture, frame)
        codes, observed = extract_codewords(raw)
        evidence = inspect_acquisition(raw)
        temperatures = evidence["sdk_temperature_inputs"]
        sensor, laser = temperatures["sensor_temperature_c"], temperatures["laser_temperature_c"]
        if (temperatures["sensor_adc_overrun"] or any(not math.isfinite(x) or not -50 <= x <= 150
                                                     for x in (sensor, laser))):
            raise ValueError("Unsupported or invalid sensor temperatures")
        name = f"frame_{index:06d}.bin"
        prepared = codes.astype("<u2", copy=False).tobytes()
        (output / name).write_bytes(prepared)
        rows.append(f"{name}\t{sensor:.9g}\t{laser:.9g}")
        frames.append({"file": name, "source_file": frame["file"], "source_sha256": _hash(raw),
                       "prepared_sha256": _hash(prepared), "temperature_inputs": temperatures,
                       "frame_counter": evidence["headers"][0]["frame_counter"]})
        if index == 0:
            np.save(output / "source_pixel_mask.npy", observed.all(axis=0), allow_pickle=False)
    (output / "frames.tsv").write_text("\n".join(rows) + "\n")
    report = {"schema_version": 1, "kind": "verified_vendor_engine_inputs", "device": device,
              "mode": 4, "input_type": 7, "width": 640, "height": 576, "frames": frames,
              "capture_manifest_sha256": _hash(original), "nvram_manifest_sha256": _hash(calibration_original),
              "calibration_blob_sha256": _hash(blobs[0]), "factory_calibration_from_same_camera": True,
              "adapter_source": "OrbbecSDK_v2 v2.10.6 RawPhaseStreamer.cpp",
              "sdk_copied_tail_pixels_excluded_from_valid_mask": 160}
    (output / "prepared.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report


def run_conversion(capture_dir: str | Path, nvram_dir: str | Path, output_dir: str | Path,
                   sdk_dir: str | Path, image: str = DEFAULT_IMAGE) -> dict:
    """Run a bounded network-isolated helper and retain depth with provenance."""
    output, sdk = Path(output_dir).resolve(), Path(sdk_dir).resolve(strict=True)
    engine = sdk / "extensions/depthengine/linux_arm64/libdepthengine.so.2.0"
    header = sdk / "src/device/femtobolt/rawphase/depthengine/k4aplugin.h"
    for required in (engine, header, HERE / "offline_depth_engine.cpp"):
        if not required.is_file():
            raise ValueError(f"Missing required file: {required}")
    if not shutil.which("docker"):
        raise ValueError("Docker is required for the local Linux depth engine")
    docker_environment = _local_docker_environment()
    output.mkdir(parents=True, exist_ok=False)
    logs = []

    def run(arguments: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, check=False,
                                env=docker_environment)
        logs.append({"command": arguments, "returncode": result.returncode,
                     "stdout": result.stdout, "stderr": result.stderr})
        (output / "execution.json").write_text(json.dumps(logs, indent=2) + "\n")
        if result.returncode:
            raise RuntimeError(f"{arguments[0]} failed ({result.returncode}): {result.stderr[-2000:]}")
        return result

    host = json.loads(run(["docker", "info", "--format", "{{json .}}"], 20).stdout)
    if host.get("OSType") != "linux" or host.get("Architecture") not in {"aarch64", "arm64"}:
        raise ValueError("This helper requires a Linux ARM64 Docker engine")
    image_check = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True, timeout=20,
                                 env=docker_environment)
    if image_check.returncode:
        run(["docker", "build", "-f", str(HERE / "Dockerfile.depth"), "-t", image, str(HERE)], 600)
    image_info = json.loads(run(["docker", "image", "inspect", image]).stdout)[0]
    inputs = prepare_capture(capture_dir, nvram_dir, output / "inputs")
    name = "pybravo-femto-" + uuid.uuid4().hex[:12]
    created = False
    process_records = []
    try:
        run(["docker", "run", "-d", "--name", name, "--network", "none", "--cap-drop", "ALL",
             "--security-opt", "no-new-privileges", "--cpus", "4", "--memory", "2g", image_info["Id"], "sleep", "600"])
        created = True
        # Copying keeps private input away from image layers and avoids host
        # file-sharing permissions. This container never has network access.
        for source, destination in ((HERE / "offline_depth_engine.cpp", "/work/offline_depth_engine.cpp"),
                                    (header, "/work/k4aplugin.h"), (engine, "/work/libdepthengine.so.2.0"),
                                    (output / "inputs", "/work/inputs")):
            run(["docker", "cp", str(source), name + ":" + destination])
        run(["docker", "exec", name, "g++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
             "-I/work", "/work/offline_depth_engine.cpp", "-ldl", "-o", "/work/offline_depth_engine"])
        for kind in ("z", "radial"):
            result = run(["docker", "exec", name, "/work/offline_depth_engine", "/work/libdepthengine.so.2.0",
                          "/work/inputs", "/work/" + kind, kind], 180)
            records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
            if not records or records[-1] != {"stage": "complete", "frames": len(inputs["frames"])}:
                raise ValueError("Engine did not confirm conversion of every frame")
            process_records.append({"output_type": kind, "events": records})
            run(["docker", "cp", name + ":/work/" + kind, str(output / kind)])
    finally:
        if created:
            run(["docker", "rm", "-f", name], 30)
    source_mask = np.load(output / "inputs/source_pixel_mask.npy", allow_pickle=False)
    frames = []
    for frame in inputs["frames"]:
        data = {}
        files = {"z_mm": output / "z" / (frame["file"] + ".z.u16"),
                 "radial_mm": output / "radial" / (frame["file"] + ".radial.u16"),
                 "amplitude": output / "z" / (frame["file"] + ".ab.u16")}
        hashes = {}
        for key, path in files.items():
            raw = path.read_bytes()
            if len(raw) != 640 * 576 * 2:
                raise ValueError("Engine output has an unexpected byte count")
            data[key] = np.frombuffer(raw, dtype="<u2").reshape(576, 640)
            hashes[key] = _hash(raw)
        valid = (data["z_mm"] > 0) & (data["radial_mm"] > 0) & source_mask
        np.savez_compressed(output / (frame["file"] + ".npz"), **data, valid=valid)
        good = data["z_mm"][valid]
        frames.append({"source_file": frame["source_file"], "output": frame["file"] + ".npz",
                       "valid_fraction": float(valid.mean()), "depth_u16_sha256": hashes,
                       "z_percentiles_mm": np.percentile(good, [0, 10, 50, 90, 100]).tolist() if good.size else []})
    report = {"schema_version": 1, "kind": "official_engine_recorded_depth", "metric_depth_available": any(
              frame["valid_fraction"] > 0 for frame in frames), "factory_calibration_used": True,
              "independent_accuracy_validated": False, "native_macos_depth_engine": False,
              "production_calibration_written": False, "frames": frames, "inputs": inputs,
              "engine_sha256": _hash(engine.read_bytes()), "plugin_header_sha256": _hash(header.read_bytes()),
              "helper_sha256": _hash((HERE / "offline_depth_engine.cpp").read_bytes()),
              "dockerfile_sha256": _hash((HERE / "Dockerfile.depth").read_bytes()),
              "docker_endpoint": docker_environment["DOCKER_HOST"],
              "docker_image_id": image_info["Id"], "engine_events": process_records,
              "units": {"z_mm": "axial depth, millimeters", "radial_mm": "radial distance, millimeters",
                        "amplitude": "engine active brightness", "zero_depth": "invalid"},
              "limitations": ["Software-rendered Linux helper on macOS; live streaming performance is untested",
                              "Independent physical accuracy and robot-to-camera registration remain unvalidated",
                              "The SDK temperature constants are reproduced, not independently calibrated",
                              "Raw vendor outputs are preserved; valid mask excludes copied input-tail pixels"]}
    (output / "depth_report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("nvram", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--sdk", type=Path, default=Path('.venv/src/orbbec-sdk-v2'))
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    args = parser.parse_args()
    report = run_conversion(args.capture, args.nvram, args.output, args.sdk, args.image)
    print(json.dumps({"report": str(args.output / 'depth_report.json'), "frames": len(report['frames']),
                      "metric_depth_available": report['metric_depth_available']}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
