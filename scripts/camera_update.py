#!/usr/bin/env python3
"""Build the camera firmware and send it to a camera over the network.

    python scripts/camera_update.py 192.168.2.2
    python scripts/camera_update.py xiaocam-4713ec.local --no-build

The camera accepts an update only when it was built with an update password
(``OTA_PASSWORD`` in the untracked ``firmware/xiao_esp32s3_cam/secrets.h``),
so the first flash of a camera, and the first with a password, go over USB.
The password is read from that file, or from ``PYBRAVO_CAMERA_OTA_PASSWORD``,
and is never printed.

Needs ``arduino-cli`` with the esp32 board package, which also supplies the
tool that does the sending.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKETCH = ROOT / "firmware" / "xiao_esp32s3_cam"
FQBN = "esp32:esp32:XIAO_ESP32S3:PSRAM=opi"
UPDATE_PORT = 3232
PASSWORD_VARIABLE = "PYBRAVO_CAMERA_OTA_PASSWORD"


def update_password(secrets: Path) -> str:
    """The update password: from the environment, else from ``secrets.h``. Empty when there is none."""
    given = os.environ.get(PASSWORD_VARIABLE, "")
    if given:
        return given
    try:
        text = secrets.read_text(encoding="utf-8")
    except OSError:
        return ""
    found = re.search(r'^\s*#define\s+OTA_PASSWORD\s+"([^"]*)"', text, flags=re.MULTILINE)
    return found.group(1) if found else ""


def without(text: str, secret: str) -> str:
    """``text`` with every appearance of ``secret`` replaced, so a tool's output can be shown."""
    return text.replace(secret, "[hidden]") if secret else text


def sending_tool() -> Path | None:
    """The network upload tool from the newest installed esp32 board package."""
    packages = Path.home() / "Library" / "Arduino15" / "packages"
    if not packages.is_dir():
        packages = Path.home() / ".arduino15" / "packages"
    found = sorted(packages.glob("esp32/hardware/esp32/*/tools/espota.py"))
    return found[-1] if found else None


def default_build_folder() -> Path:
    return Path.home() / ".cache" / "pybravo" / "camera-firmware"


def build(build_folder: Path) -> Path:
    """Compile the sketch and return the firmware file. Raises RuntimeError with the compiler's last lines."""
    if shutil.which("arduino-cli") is None:
        raise RuntimeError("arduino-cli is not installed")
    build_folder.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(["arduino-cli", "compile", "--fqbn", FQBN, "--build-path", str(build_folder), str(SKETCH)],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError("the firmware did not compile:\n" + (done.stdout + done.stderr).strip()[-1500:])
    return firmware_file(build_folder)


def firmware_file(build_folder: Path) -> Path:
    return build_folder / f"{SKETCH.name}.ino.bin"


def send(address: str, firmware: Path, password: str, tool: Path) -> tuple[bool, str]:
    """Send the firmware. Returns whether the camera took it and the tool's last lines, password removed."""
    done = subprocess.run([sys.executable, str(tool), "-i", address, "-p", str(UPDATE_PORT), f"--auth={password}",
                           "-f", str(firmware)], capture_output=True, text=True)
    lines = [line for line in without(done.stdout + done.stderr, password).splitlines() if line.strip()]
    return done.returncode == 0, "\n".join(lines[-4:])


def camera_info(address: str, timeout_s: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://{address}/info", timeout=timeout_s) as response:
            return json.loads(response.read())
    except (OSError, ValueError, urllib.error.URLError):
        return None


def wait_for_camera(address: str, limit_s: float = 60.0) -> dict | None:
    """The camera's status once it answers again after restarting, or None if it does not in time."""
    deadline = time.monotonic() + limit_s
    time.sleep(3.0)                                       # give it time to go down first
    while time.monotonic() < deadline:
        info = camera_info(address)
        if info is not None:
            return info
        time.sleep(1.0)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the camera firmware and send it to a camera over the network.")
    parser.add_argument("address", help="the camera's address or name, such as 192.168.2.2 or xiaocam-4713ec.local")
    parser.add_argument("--no-build", action="store_true", help="send the firmware built last time")
    parser.add_argument("--build-folder", type=Path, default=default_build_folder(), help="where the build is kept")
    parser.add_argument("--secrets", type=Path, default=SKETCH / "secrets.h", help="the file holding OTA_PASSWORD")
    options = parser.parse_args(argv)

    password = update_password(options.secrets)
    if not password:
        print(f"No update password: set OTA_PASSWORD in {options.secrets} (or {PASSWORD_VARIABLE}), flash the camera "
              "once over USB so it has it, and updates over the network work from then on.", file=sys.stderr)
        return 2
    tool = sending_tool()
    if tool is None:
        print("The esp32 board package is not installed: arduino-cli core install esp32:esp32", file=sys.stderr)
        return 2

    before = camera_info(options.address)
    if before is None:
        print(f"No camera answers at {options.address}.", file=sys.stderr)
        return 1
    if before.get("ota") is False:
        print("This camera's firmware does not accept updates over the network. Flash it once over USB.", file=sys.stderr)
        return 1

    try:
        firmware = firmware_file(options.build_folder) if options.no_build else build(options.build_folder)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not firmware.is_file():
        print(f"No built firmware at {firmware}. Run without --no-build.", file=sys.stderr)
        return 1

    print(f"Sending {firmware.stat().st_size // 1024} kB to {before.get('name') or options.address} "
          f"(running {before.get('firmware')})...")
    started = time.monotonic()
    accepted, detail = send(options.address, firmware, password, tool)
    if not accepted:
        print(f"The camera did not take the update:\n{detail}", file=sys.stderr)
        return 1
    after = wait_for_camera(options.address)
    if after is None:
        print("The update was sent, but the camera has not answered since. Check it over USB.", file=sys.stderr)
        return 1
    print(f"Done in {time.monotonic() - started:.0f} s. The camera is running {after.get('firmware')}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
