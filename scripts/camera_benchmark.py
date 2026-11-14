#!/usr/bin/env python3
"""Measure a network camera and check it against the pyBravo camera interface.

The interface is described in docs/camera-firmware.md. This script needs only
the standard library and the pybravo package; it decodes no images.

Usage:
    python scripts/camera_benchmark.py http://192.168.0.50
    python scripts/camera_benchmark.py http://192.168.0.50 --seconds 10 --captures 5
    python scripts/camera_benchmark.py --discover
    python scripts/camera_benchmark.py http://192.168.0.50 --json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pybravo.vision.discovery import DISCOVERY_PORT, discover_cameras, probe_camera  # noqa: E402
from pybravo.vision.mjpeg import MjpegReader, boundary_from_content_type, jpeg_size  # noqa: E402
from pybravo.vision.udp_stream import UdpFrameReceiver  # noqa: E402

_INFO_FIELDS = (
    "service", "api", "id", "name", "firmware", "stream_port", "width", "height", "quality", "fps", "rssi", "time",
)


def _stats(values: list[float]) -> dict:
    if not values:
        return {"min": None, "avg": None, "max": None}
    return {"min": min(values), "avg": sum(values) / len(values), "max": max(values)}


def measure_capture(capture_url: str, count: int = 5, timeout_s: float = 10.0) -> dict:
    """Time ``count`` single captures taken one after another."""
    times_ms: list[float] = []
    sizes: list[int] = []
    errors: list[str] = []
    resolution = None
    stamped = True
    for _ in range(count):
        started = time.monotonic()
        try:
            with urllib.request.urlopen(capture_url, timeout=timeout_s) as response:
                data = response.read()
                stamped = stamped and bool(response.headers.get("X-Timestamp")) and bool(response.headers.get("X-Seq"))
        except OSError as exc:
            errors.append(str(exc))
            continue
        times_ms.append((time.monotonic() - started) * 1000.0)
        sizes.append(len(data))
        resolution = jpeg_size(data) or resolution
    return {
        "requested": count,
        "ok": len(times_ms),
        "errors": errors,
        "ms": _stats(times_ms),
        "bytes": _stats([float(size) for size in sizes]),
        "resolution": list(resolution) if resolution else None,
        "stamped": stamped and bool(times_ms),
    }


def measure_stream(stream_url: str, seconds: float = 8.0, timeout_s: float = 6.0) -> dict:
    """Read the stream for ``seconds`` and report rate, frame size and gaps."""
    arrivals: list[float] = []
    sizes: list[int] = []
    seqs: list[int] = []
    has_length = True
    has_timestamp = True
    resolution = None
    error = None
    content_type = None
    first_byte_ms = None
    started = time.monotonic()
    try:
        with urllib.request.urlopen(stream_url, timeout=timeout_s) as response:
            content_type = response.headers.get("Content-Type")
            reader = MjpegReader(response, boundary_from_content_type(content_type))
            first_byte_ms = (time.monotonic() - started) * 1000.0
            while time.monotonic() - started < seconds:
                part = reader.read_part()
                if part is None:
                    error = "stream ended"
                    break
                arrivals.append(time.monotonic())
                sizes.append(len(part.jpeg))
                resolution = resolution or jpeg_size(part.jpeg)
                has_length = has_length and "content-length" in part.headers
                has_timestamp = has_timestamp and part.timestamp is not None
                if part.seq is not None:
                    seqs.append(part.seq)
    except OSError as exc:
        error = str(exc)

    gaps_ms = [(later - earlier) * 1000.0 for earlier, later in zip(arrivals, arrivals[1:])]
    span = arrivals[-1] - arrivals[0] if len(arrivals) > 1 else 0.0
    dropped = None
    if len(seqs) == len(arrivals) and len(seqs) > 1:
        dropped = (seqs[-1] - seqs[0] + 1) - len(seqs)
    return {
        "frames": len(arrivals),
        "fps": (len(arrivals) - 1) / span if span > 0 else 0.0,
        "gap_ms": _stats(gaps_ms),
        "bytes": _stats([float(size) for size in sizes]),
        "mbit_s": (sum(sizes[1:]) * 8 / span / 1e6) if span > 0 else 0.0,
        "resolution": list(resolution) if resolution else None,
        "content_type": content_type,
        "first_byte_ms": first_byte_ms,
        "has_content_length": has_length and bool(arrivals),
        "has_timestamp": has_timestamp and bool(arrivals),
        "has_seq": bool(seqs) and len(seqs) == len(arrivals),
        "dropped": dropped,
        "error": error,
    }


def measure_udp(host: str, seconds: float = 8.0, *, port: int = DISCOVERY_PORT, timeout_s: float = 3.0) -> dict:
    """Subscribe to UDP video for ``seconds`` and report rate, frame size and losses."""
    arrivals: list[float] = []
    sizes: list[int] = []
    seqs: list[int] = []
    resolution = None
    error = None
    incomplete = 0
    started = time.monotonic()
    try:
        with UdpFrameReceiver(host, port, timeout_s=timeout_s) as receiver:
            while time.monotonic() - started < seconds:
                frame = receiver.read_frame()
                if frame is None:
                    error = "no frames arrived"
                    break
                arrivals.append(time.monotonic())
                sizes.append(len(frame.jpeg))
                seqs.append(frame.seq)
                resolution = resolution or jpeg_size(frame.jpeg)
            incomplete = receiver.incomplete
    except OSError as exc:
        error = str(exc)

    gaps_ms = [(later - earlier) * 1000.0 for earlier, later in zip(arrivals, arrivals[1:])]
    span = arrivals[-1] - arrivals[0] if len(arrivals) > 1 else 0.0
    return {
        "frames": len(arrivals),
        "fps": (len(arrivals) - 1) / span if span > 0 else 0.0,
        "gap_ms": _stats(gaps_ms),
        "bytes": _stats([float(size) for size in sizes]),
        "mbit_s": (sum(sizes[1:]) * 8 / span / 1e6) if span > 0 else 0.0,
        "resolution": list(resolution) if resolution else None,
        # Frames that arrived with a datagram missing and were abandoned.
        "incomplete": incomplete,
        # Sequence numbers never seen. The counter is shared with the HTTP
        # stream and captures, so another reader's frames count here too.
        "skipped": (seqs[-1] - seqs[0] + 1) - len(seqs) if len(seqs) > 1 else 0,
        "error": error,
    }


def check_contract(camera: dict, stream: dict, capture: dict, *, discovery_timeout_s: float = 1.0,
                   discovery_targets: list[tuple[str, int]] | None = None,
                   discovery_adapters: list[dict] | None = None) -> list[dict]:
    """Pass or fail for each item of the interface, from measurements already taken."""
    version_two = int(camera.get("api") or 1) >= 2
    items: list[dict] = []

    def item(name: str, ok: bool, detail: str, *, required: bool = True) -> None:
        items.append({"item": name, "ok": bool(ok), "detail": detail, "required": required})

    item("stream delivers frames", stream["frames"] > 1, f"{stream['frames']} frames, {stream['fps']:.1f} fps"
         + (f" ({stream['error']})" if stream["error"] else ""))
    item("stream parts carry Content-Length", stream["has_content_length"], "per-part length present"
         if stream["has_content_length"] else "missing; the reader has to scan for the next boundary")
    item("capture returns a JPEG", capture["ok"] > 0 and capture["resolution"] is not None,
         f"{capture['ok']}/{capture['requested']} captures" + (f" ({capture['errors'][0]})" if capture["errors"] else ""))
    item("/info identifies the camera", version_two, f"api {camera.get('api')}, id {camera.get('id')}"
         if version_two else "no /info: this is a version 1 camera", required=False)
    if version_two:
        missing = [field for field in _INFO_FIELDS if field not in camera]
        item("/info has every field", not missing, "all present" if not missing else "missing " + ", ".join(missing))
        item("stream parts carry X-Timestamp", stream["has_timestamp"], "present" if stream["has_timestamp"] else "missing")
        item("stream parts carry X-Seq", stream["has_seq"], "present" if stream["has_seq"] else "missing")
        item("capture carries X-Timestamp and X-Seq", capture["stamped"], "present" if capture["stamped"] else "missing")
        found = discover_cameras(discovery_timeout_s, adapters=discovery_adapters, targets=discovery_targets or [])
        answered = any(entry.get("id") == camera.get("id") for entry in found)
        item("answers the discovery broadcast", answered,
             "answered" if answered else f"no reply from {camera.get('id')} ({len(found)} other camera(s) answered)")
    return items


def run(base_url: str, *, seconds: float, captures: int, stream_url: str | None = None,
        discovery_targets: list[tuple[str, int]] | None = None,
        discovery_adapters: list[dict] | None = None, udp_port: int = DISCOVERY_PORT) -> dict:
    """Probe, measure and check one camera."""
    camera = probe_camera(base_url)
    stream = measure_stream(stream_url or camera["stream_url"], seconds)
    capture = measure_capture(camera["capture_url"], captures)
    udp = measure_udp(camera["ip"], seconds, port=udp_port) if camera.get("udp_stream") else None
    contract = check_contract(camera, stream, capture, discovery_targets=discovery_targets,
                              discovery_adapters=discovery_adapters)
    return {"camera": camera, "stream": stream, "udp": udp, "capture": capture, "contract": contract}


def _fmt(value: float | None, pattern: str = "{:.0f}") -> str:
    return "-" if value is None else pattern.format(value)


def format_report(report: dict) -> str:
    camera, stream, capture = report["camera"], report["stream"], report["capture"]
    lines = [
        f"Camera      {camera.get('name') or camera.get('ip')}  (interface version {camera.get('api')})",
        f"Address     {camera['base_url']}",
    ]
    if int(camera.get("api") or 1) >= 2:
        lines.append(f"Firmware    {camera.get('firmware')}  sensor {camera.get('sensor')}  signal {camera.get('rssi')} dBm")
    resolution = stream["resolution"] or capture["resolution"]
    lines += [
        "",
        "Stream",
        f"  resolution      {resolution[0]}x{resolution[1]}" if resolution else "  resolution      unknown",
        f"  frame rate      {stream['fps']:.2f} fps over {stream['frames']} frames",
        f"  gap between     {_fmt(stream['gap_ms']['min'])} / {_fmt(stream['gap_ms']['avg'])} / "
        f"{_fmt(stream['gap_ms']['max'])} ms (min / avg / max)",
        f"  frame size      {_fmt(stream['bytes']['min'])} / {_fmt(stream['bytes']['avg'])} / "
        f"{_fmt(stream['bytes']['max'])} bytes",
        f"  throughput      {stream['mbit_s']:.2f} Mbit/s",
        f"  dropped frames  {'unknown' if stream['dropped'] is None else stream['dropped']}",
    ]
    udp = report.get("udp")
    if udp:
        lines += [
            "",
            "UDP video",
            f"  frame rate      {udp['fps']:.2f} fps over {udp['frames']} frames"
            + (f" ({udp['error']})" if udp["error"] else ""),
            f"  gap between     {_fmt(udp['gap_ms']['min'])} / {_fmt(udp['gap_ms']['avg'])} / "
            f"{_fmt(udp['gap_ms']['max'])} ms (min / avg / max)",
            f"  throughput      {udp['mbit_s']:.2f} Mbit/s",
            f"  lost frames     {udp['incomplete']} arrived incomplete, {udp['skipped']} sequence numbers skipped",
        ]
    lines += [
        "",
        "Single capture",
        f"  time            {_fmt(capture['ms']['min'])} / {_fmt(capture['ms']['avg'])} / "
        f"{_fmt(capture['ms']['max'])} ms over {capture['ok']} captures",
        "",
        "Interface",
    ]
    for entry in report["contract"]:
        mark = "pass" if entry["ok"] else ("FAIL" if entry["required"] else "note")
        lines.append(f"  [{mark}] {entry['item']}: {entry['detail']}")
    return "\n".join(lines)


def format_discovery(cameras: list[dict]) -> str:
    if not cameras:
        return "No camera answered the discovery broadcast."
    lines = [f"{len(cameras)} camera(s) answered:"]
    for camera in cameras:
        lines.append(
            f"  {camera.get('name')}  id {camera.get('id')}  {camera.get('base_url')}  "
            f"firmware {camera.get('firmware')}  via adapter {camera.get('adapter_ip') or 'unknown'}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", nargs="?", help="camera address, for example http://192.168.0.50")
    parser.add_argument("--seconds", type=float, default=8.0, help="how long to read the stream (default 8)")
    parser.add_argument("--captures", type=int, default=5, help="how many single captures to time (default 5)")
    parser.add_argument("--stream-url", help="stream address, when it is not on port 81 of the camera")
    parser.add_argument("--discover", action="store_true", help="list cameras that answer the discovery broadcast")
    parser.add_argument("--timeout", type=float, default=1.5, help="seconds to wait for discovery replies")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    if args.discover:
        cameras = discover_cameras(args.timeout)
        print(json.dumps(cameras, indent=2) if args.json else format_discovery(cameras))
        return 0 if cameras else 1
    if not args.url:
        parser.error("give a camera address, or --discover")

    try:
        report = run(args.url, seconds=args.seconds, captures=args.captures, stream_url=args.stream_url)
    except (OSError, urllib.error.URLError) as exc:
        print(f"Could not reach the camera at {args.url}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    failed = [entry for entry in report["contract"] if entry["required"] and not entry["ok"]]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
