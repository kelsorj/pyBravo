"""Stage a reviewable, one-time installer for narrowly scoped macOS USB access.

This module never installs files or changes sudo policy. Its generated installer
must be run separately by an administrator. The installed program is a standalone
native transport helper; Python, Docker and the web server remain unprivileged.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

HELPER_PATH = "/Library/PrivilegedHelperTools/org.pybravo.femto-live-capture"
RULE_PATH = "/private/etc/sudoers.d/pybravo-femto-camera"
WIDE_HELPER_PATH = "/Library/PrivilegedHelperTools/org.pybravo.femto-wide-capture"
WIDE_RULE_PATH = "/private/etc/sudoers.d/pybravo-femto-wide-camera"
SYSTEM_LIBRARIES = {
    "/System/Library/Frameworks/CoreFoundation.framework/Versions/A/CoreFoundation",
    "/System/Library/Frameworks/IOKit.framework/Versions/A/IOKit",
    "/System/Library/Frameworks/Security.framework/Versions/A/Security",
    "/usr/lib/libc++.1.dylib",
    "/usr/lib/libSystem.B.dylib",
}


def _validate_identity(username: str, serial: str) -> None:
    if not isinstance(username, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", username):
        raise ValueError("Username must be a literal local account name")
    if username == "root":
        raise ValueError("Select the non-root account that runs the viewer")
    if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", serial):
        raise ValueError("Serial must contain only letters and numbers")


def _mode_settings(mode: str) -> tuple[str, str, list[str]]:
    if mode == "nfov":
        return HELPER_PATH, RULE_PATH, []
    if mode == "wfov-binned":
        return WIDE_HELPER_PATH, WIDE_RULE_PATH, ["--depth-mode", "wfov-binned"]
    raise ValueError("Mode must be nfov or wfov-binned")


def render_sudoers(username: str, serial: str, sha256: str, *, mode: str = "nfov") -> str:
    """Permit one immutable native program with one exact argument string."""
    _validate_identity(username, serial)
    helper_path, _, extra_arguments = _mode_settings(mode)
    if not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
        raise ValueError("A lowercase SHA256 digest is required")
    arguments = " ".join(["--serial", serial, "--fps", "15", *extra_arguments])
    return (
        "# pyBravo Femto Bolt USB capture only; installed by its reviewed local installer.\n"
        f"{username} ALL=(root) NOPASSWD: NOSETENV: sha256:{sha256} "
        f"{helper_path} {arguments}\n"
    )


def render_installer(binary: bytes, username: str, serial: str, *, mode: str = "nfov") -> str:
    """Return a self-contained installer; do not execute it."""
    if not isinstance(binary, bytes) or not 1 <= len(binary) <= 16 * 1024 * 1024:
        raise ValueError("Expected a bounded native helper binary")
    helper_path, rule_path, _ = _mode_settings(mode)
    digest = hashlib.sha256(binary).hexdigest()
    rule = render_sudoers(username, serial, digest, mode=mode)
    encoded = "\n".join(textwrap.wrap(base64.b64encode(binary).decode("ascii"), 76))
    template = r'''#!/bin/sh
# One-time, administrator-reviewed installation. No camera or robot is opened.
# Refuses upgrades: an existing installation must match these exact bytes.
set -eu
PATH=/usr/bin:/bin:/usr/sbin:/sbin
LC_ALL=C
export PATH LC_ALL
unset PERL5OPT PERL5LIB PERLLIB ENV BASH_ENV CDPATH
umask 077
cd /
fail() { printf '%s\n' "$*" >&2; exit 1; }
[ "$#" -eq 0 ] || fail 'This installer takes no arguments.'
[ "$(/usr/bin/id -u)" -eq 0 ] || fail 'Run this reviewed installer once with sudo.'
[ "$(/usr/bin/uname -s)" = Darwin ] || fail 'This installer requires macOS.'
helper='@@HELPER@@'
rule='@@RULE@@'
expected='@@SHA@@'
helper_stage=''
rule_stage=''
success=0
cleanup() {
    status=$?
    trap - EXIT HUP INT TERM
    if [ "$success" -ne 1 ]; then
        # Roll back only our own newly linked inodes. Never overwrite prior files.
        if [ -n "$rule_stage" ] && [ "$rule" -ef "$rule_stage/policy" ]; then /bin/rm -f "$rule"; fi
        if [ -n "$helper_stage" ] && [ "$helper" -ef "$helper_stage/payload" ]; then /bin/rm -f "$helper"; fi
    fi
    if [ -n "$helper_stage" ]; then /bin/rm -f "$helper_stage/payload"; /bin/rmdir "$helper_stage"; fi
    if [ -n "$rule_stage" ]; then /bin/rm -f "$rule_stage/policy"; /bin/rmdir "$rule_stage"; fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
no_acl() {
    [ -z "$(/bin/ls -lde "$1" | /usr/bin/sed -n '2p')" ] || fail "Unexpected ACL: $1"
}
safe_dir() {
    [ ! -L "$1" ] && [ -d "$1" ] || fail "Missing or symlinked directory: $1"
    [ "$(/usr/bin/stat -f '%u:%g' "$1")" = 0:0 ] || fail "Directory is not root:wheel: $1"
    mode=$(/usr/bin/stat -f '%OLp' "$1")
    [ "$((0$mode & 022))" -eq 0 ] || fail "Directory is writable by others: $1"
    no_acl "$1"
}
safe_file() {
    [ ! -L "$1" ] && [ -f "$1" ] || fail "Unexpected file type: $1"
    [ "$(/usr/bin/stat -f '%u:%g:%OLp:%l' "$1")" = "0:0:$2:1" ] || fail "Unexpected file permissions: $1"
    no_acl "$1"
}
file_hash() { hash=$(/usr/bin/shasum -a 256 "$1"); printf '%s' "${hash%% *}"; }
for directory in / /Library /Library/PrivilegedHelperTools /private /private/etc /private/etc/sudoers.d; do
    safe_dir "$directory"
done
for config in /Library/PrivilegedHelperTools/OrbbecSDKConfig.xml /Library/PrivilegedHelperTools/DeviceInfoConfigOEM.xml; do
    [ ! -e "$config" ] && [ ! -L "$config" ] || fail "Unexpected external SDK configuration: $config"
done
[ "$(/usr/bin/id -u '@@USERNAME@@')" -gt 0 ] || fail 'Configured viewer account is not an ordinary local user.'
/usr/sbin/visudo -c -q || fail 'Existing sudo policy does not validate.'
# Require the standard include; never edit the main sudoers file.
/usr/bin/grep -Eq '^[[:space:]]*([#@]includedir)[[:space:]]+(/private)?/etc/sudoers\.d/?[[:space:]]*$' /private/etc/sudoers \
    || fail 'The main sudoers file does not include the standard sudoers.d directory.'
helper_stage=$(/usr/bin/mktemp -d /Library/PrivilegedHelperTools/.pybravo-femto.XXXXXXXX)
rule_stage=$(/usr/bin/mktemp -d /private/etc/sudoers.d/.pybravo-femto.XXXXXXXX)
/usr/bin/base64 -D > "$helper_stage/payload" <<'PYBRAVO_EMBEDDED_CAPTURE'
@@BINARY@@
PYBRAVO_EMBEDDED_CAPTURE
[ "$(file_hash "$helper_stage/payload")" = "$expected" ] || fail 'Embedded binary checksum mismatch.'
/bin/chmod 755 "$helper_stage/payload"
/usr/sbin/chown root:wheel "$helper_stage/payload"
/usr/bin/codesign --verify --strict "$helper_stage/payload" || fail 'Native helper signature failed verification.'
/bin/cat > "$rule_stage/policy" <<'PYBRAVO_EXACT_USB_POLICY'
@@POLICY@@PYBRAVO_EXACT_USB_POLICY
/bin/chmod 440 "$rule_stage/policy"
/usr/sbin/chown root:wheel "$rule_stage/policy"
/usr/sbin/visudo -c -q -f "$rule_stage/policy" || fail 'Generated sudo policy does not validate.'
if [ -e "$helper" ] || [ -L "$helper" ]; then
    safe_file "$helper" 755
    [ "$(file_hash "$helper")" = "$expected" ] || fail 'A different helper is already installed; refusing to replace it.'
fi
if [ -e "$rule" ] || [ -L "$rule" ]; then
    safe_file "$rule" 440
    /usr/bin/cmp -s "$rule_stage/policy" "$rule" || fail 'A different sudo rule is already installed; refusing to replace it.'
fi
# Hard links publish complete verified files without overwriting an existing name.
if [ ! -e "$helper" ]; then /bin/ln "$helper_stage/payload" "$helper"; fi
if [ ! -e "$rule" ]; then /bin/ln "$rule_stage/policy" "$rule"; fi
/usr/sbin/visudo -c -q || fail 'Combined sudo policy failed; new files will be removed.'
success=1
printf '%s\n' 'Installed fixed Femto Bolt @@MODE@@ capture permission for @@USERNAME@@, serial @@SERIAL@@, 15 FPS.'
printf '%s\n' 'The viewer, Python and Docker still run as your ordinary user.'
'''
    replacements = {
        "@@HELPER@@": helper_path, "@@RULE@@": rule_path, "@@SHA@@": digest,
        "@@USERNAME@@": username, "@@SERIAL@@": serial, "@@BINARY@@": encoded,
        "@@POLICY@@": rule, "@@MODE@@": mode,
    }
    for marker, replacement in replacements.items():
        template = template.replace(marker, replacement)
    return template


def _command(arguments: list[str]) -> str:
    result = subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=15)
    return result.stdout


def prepare_bundle(binary: Path, output_dir: Path, *, username: str, serial: str, mode: str = "nfov") -> dict:
    """Copy and audit the helper, then stage the installer and manifest locally."""
    _validate_identity(username, serial)
    helper_path, rule_path, extra_arguments = _mode_settings(mode)
    if sys.platform != "darwin":
        raise RuntimeError("The helper must be audited on macOS")
    if os.geteuid() == 0:
        raise RuntimeError("Preparation runs as your ordinary user, never as root")
    if binary.is_symlink() or not binary.is_file():
        raise ValueError("Native helper must be a regular, non-symlink file")
    data = binary.read_bytes()
    if not 1 <= len(data) <= 16 * 1024 * 1024:
        raise ValueError("Native helper size is outside the expected bound")
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    staged_binary = output_dir / "femto_live_capture"
    staged_binary.write_bytes(data)
    staged_binary.chmod(0o700)
    libraries = _command(["/usr/bin/otool", "-L", str(staged_binary)])
    linked = {line.strip().split(" (", 1)[0] for line in libraries.splitlines()[1:] if line.strip()}
    if linked != SYSTEM_LIBRARIES:
        raise ValueError(f"Helper must link only the reviewed system libraries: {sorted(linked)}")
    if "LC_RPATH" in _command(["/usr/bin/otool", "-l", str(staged_binary)]):
        raise ValueError("Helper must not contain runtime library search paths")
    if _command(["/usr/bin/lipo", "-archs", str(staged_binary)]).strip() != "arm64":
        raise ValueError("Expected the native Apple Silicon helper")
    _command(["/usr/bin/codesign", "--verify", "--strict", str(staged_binary)])
    digest = hashlib.sha256(data).hexdigest()
    installer = output_dir / "install.sh"
    installer.write_text(render_installer(data, username, serial, mode=mode), encoding="utf-8")
    installer.chmod(0o700)
    _command(["/bin/sh", "-n", str(installer)])
    policy = output_dir / "sudoers.txt"
    policy.write_text(render_sudoers(username, serial, digest, mode=mode), encoding="utf-8")
    policy.chmod(0o600)
    _command(["/usr/sbin/visudo", "-c", "-q", "-f", str(policy)])
    manifest = {
        "installed": False, "username": username, "serial": serial, "fps": 15, "depth_mode": mode,
        "helper_sha256": digest, "helper_bytes": len(data), "helper_destination": helper_path,
        "sudoers_destination": rule_path, "installer": str(installer.resolve()),
        "installer_sha256": hashlib.sha256(installer.read_bytes()).hexdigest(),
        "dynamic_libraries": sorted(linked), "runtime_search_paths": [],
        "allowed_command": [helper_path, "--serial", serial, "--fps", "15", *extra_arguments],
    }
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--mode", choices=("nfov", "wfov-binned"), default="nfov")
    args = parser.parse_args()
    print(json.dumps(prepare_bundle(args.binary, args.output_dir, username=args.username,
                                   serial=args.serial, mode=args.mode), indent=2))


if __name__ == "__main__":
    main()
