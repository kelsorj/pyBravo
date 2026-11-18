"""Validate scoped USB permission bundles without installing or invoking sudo."""

import base64
import hashlib
import json
import re
import stat
import subprocess

import pytest

from experimental.femto_macos import prepare_usb_access as usb

USER = "camera_user"
SERIAL = "SYNTHETICBOLT"
BINARY = b"synthetic native helper\x00\x01\xff"
DIGEST = hashlib.sha256(BINARY).hexdigest()


def test_policy_authorizes_only_digest_bound_helper_and_exact_camera_arguments():
    policy = usb.render_sudoers(USER, SERIAL, DIGEST)
    rules = [line for line in policy.splitlines() if not line.startswith("#")]
    assert rules == [
        f"{USER} ALL=(root) NOPASSWD: NOSETENV: sha256:{DIGEST} "
        f"{usb.HELPER_PATH} --serial {SERIAL} --fps 15",
    ]
    assert "*" not in policy
    assert "/bin/sh" not in policy
    assert "python" not in policy.lower()
    assert "docker" not in policy.lower()


@pytest.mark.parametrize("username", ["root", "", None, "Root", "a b", "a\nb", "a;id", "$(id)",
                                      "a*", "%admin", "+netgroup", "a" * 33, "üser", "-bad"])
def test_untrusted_or_root_account_names_are_refused(username):
    with pytest.raises(ValueError):
        usb.render_sudoers(username, SERIAL, DIGEST)
    with pytest.raises(ValueError):
        usb.render_installer(BINARY, username, SERIAL)


@pytest.mark.parametrize("serial", ["", None, "a b", "a\nb", "a;id", "$(id)", "*", "a" * 65,
                                    "--fps", "á", "a'", "a:", "a,"])
def test_serial_cannot_inject_shell_or_sudoers_syntax(serial):
    with pytest.raises(ValueError):
        usb.render_sudoers(USER, serial, DIGEST)
    with pytest.raises(ValueError):
        usb.render_installer(BINARY, USER, serial)


@pytest.mark.parametrize("digest", [None, "", "f" * 63, "f" * 65, "F" * 64, "g" * 64, "0" * 63 + "\n"])
def test_invalid_command_digest_is_refused(digest):
    with pytest.raises(ValueError, match="SHA256"):
        usb.render_sudoers(USER, SERIAL, digest)


@pytest.mark.parametrize("binary", [None, "text", bytearray(b"native"), b""], ids=["none", "str", "mutable", "empty"])
def test_installer_requires_immutable_nonempty_binary(binary):
    with pytest.raises(ValueError, match="bounded"):
        usb.render_installer(binary, USER, SERIAL)


def test_installer_rejects_oversized_binary():
    with pytest.raises(ValueError, match="bounded"):
        usb.render_installer(bytes(16 * 1024 * 1024 + 1), USER, SERIAL)


def test_installer_embeds_exact_helper_bytes_digest_and_single_policy(tmp_path):
    script = usb.render_installer(BINARY, USER, SERIAL)
    encoded = script.split("<<'PYBRAVO_EMBEDDED_CAPTURE'\n", 1)[1].split("\nPYBRAVO_EMBEDDED_CAPTURE", 1)[0]
    policy = script.split("<<'PYBRAVO_EXACT_USB_POLICY'\n", 1)[1].split("PYBRAVO_EXACT_USB_POLICY", 1)[0]
    assert base64.b64decode(encoded, validate=False) == BINARY
    assert f"expected='{DIGEST}'" in script
    assert policy == usb.render_sudoers(USER, SERIAL, DIGEST)
    assert "@@" not in script
    installer = tmp_path / "install.sh"
    installer.write_text(script)
    # Parse the shell without running any command in the generated installer.
    result = subprocess.run(["/bin/sh", "-n", str(installer)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_installer_refuses_existing_unexpected_files_and_rolls_back_only_owned_links():
    script = usb.render_installer(BINARY, USER, SERIAL)
    # The root-only shell is never executed by tests. These structural checks
    # pin its safety-critical checks and publish/rollback ordering for review.
    assert '[ ! -L "$1" ] && [ -d "$1" ]' in script
    assert '[ ! -L "$1" ] && [ -f "$1" ]' in script
    assert '"0:0:$2:1"' in script
    assert '"$((0$mode & 022))" -eq 0' in script
    assert 'no_acl "$1"' in script
    assert 'safe_file "$helper" 755' in script
    assert 'safe_file "$rule" 440' in script
    assert '"$(file_hash "$helper")" = "$expected"' in script
    assert '/usr/bin/cmp -s "$rule_stage/policy" "$rule"' in script
    assert '[ "$rule" -ef "$rule_stage/policy" ]' in script
    assert '[ "$helper" -ef "$helper_stage/payload" ]' in script
    assert 'rm -rf' not in script
    publish = script.index('/bin/ln "$helper_stage/payload" "$helper"')
    assert script.index('/usr/bin/codesign --verify --strict') < publish
    assert script.index('/usr/sbin/visudo -c -q -f') < publish
    assert script.index('safe_file "$helper" 755') < publish
    assert script.index('safe_file "$rule" 440') < publish
    assert script.index("Combined sudo policy failed") > publish
    assert re.search(r"\nsuccess=1\n", script).start() > script.index("Combined sudo policy failed")


def test_installer_rejects_unsafe_sdk_config_and_normalizes_execution_environment():
    script = usb.render_installer(BINARY, USER, SERIAL)
    assert "PATH=/usr/bin:/bin:/usr/sbin:/sbin" in script
    assert "unset PERL5OPT PERL5LIB PERLLIB ENV BASH_ENV CDPATH" in script
    assert "umask 077\ncd /" in script
    assert '[ "$#" -eq 0 ]' in script
    assert '[ "$(/usr/bin/id -u)" -eq 0 ]' in script
    assert "OrbbecSDKConfig.xml" in script
    assert "DeviceInfoConfigOEM.xml" in script
    assert '[ ! -e "$config" ] && [ ! -L "$config" ]' in script
    assert "never edit the main sudoers file" in script


@pytest.fixture
def staging(tmp_path, monkeypatch):
    binary = tmp_path / "native_helper"
    binary.write_bytes(BINARY)
    output = tmp_path / "bundle"
    state = {"calls": [], "libraries": usb.SYSTEM_LIBRARIES.copy(), "load_commands": "LC_LOAD_DYLIB",
             "architecture": "arm64", "failure": None}
    monkeypatch.setattr(usb.sys, "platform", "darwin")
    monkeypatch.setattr(usb.os, "geteuid", lambda: 501)

    def command(arguments):
        state["calls"].append(arguments)
        if state["failure"] == arguments[0]:
            raise subprocess.CalledProcessError(1, arguments)
        if arguments[:2] == ["/usr/bin/otool", "-L"]:
            return str(binary) + ":\n" + "".join(f"\t{lib} (compatibility version 1.0)\n"
                                                  for lib in sorted(state["libraries"]))
        if arguments[:2] == ["/usr/bin/otool", "-l"]:
            return state["load_commands"]
        if arguments[0] == "/usr/bin/lipo":
            return state["architecture"]
        return ""

    monkeypatch.setattr(usb, "_command", command)
    return binary, output, state


def test_staging_audits_an_exclusive_private_copy_without_installing(staging):
    binary, output, state = staging
    report = usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert report["installed"] is False
    assert report["helper_sha256"] == DIGEST
    assert report["helper_bytes"] == len(BINARY)
    assert report["allowed_command"] == [usb.HELPER_PATH, "--serial", SERIAL, "--fps", "15"]
    assert report["installer_sha256"] == hashlib.sha256((output / "install.sh").read_bytes()).hexdigest()
    assert json.loads((output / "manifest.json").read_text()) == report
    assert (output / "femto_live_capture").read_bytes() == BINARY
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert stat.S_IMODE((output / "femto_live_capture").stat().st_mode) == 0o700
    assert stat.S_IMODE((output / "install.sh").stat().st_mode) == 0o700
    assert stat.S_IMODE((output / "sudoers.txt").stat().st_mode) == 0o600
    assert state["calls"] == [
        ["/usr/bin/otool", "-L", str(output / "femto_live_capture")],
        ["/usr/bin/otool", "-l", str(output / "femto_live_capture")],
        ["/usr/bin/lipo", "-archs", str(output / "femto_live_capture")],
        ["/usr/bin/codesign", "--verify", "--strict", str(output / "femto_live_capture")],
        ["/bin/sh", "-n", str(output / "install.sh")],
        ["/usr/sbin/visudo", "-c", "-q", "-f", str(output / "sudoers.txt")],
    ]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_wrong_platform_cannot_stage_permission_bundle(staging, monkeypatch, platform):
    binary, output, state = staging
    monkeypatch.setattr(usb.sys, "platform", platform)
    with pytest.raises(RuntimeError, match="macOS"):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not output.exists()
    assert state["calls"] == []


def test_staging_refuses_root_and_never_executes_install_script(staging, monkeypatch):
    binary, output, state = staging
    monkeypatch.setattr(usb.os, "geteuid", lambda: 0)
    with pytest.raises(RuntimeError, match="never as root"):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not output.exists()
    assert state["calls"] == []


def test_source_symlink_is_not_audited_as_if_it_were_immutable(staging):
    binary, output, state = staging
    link = binary.parent / "linked_helper"
    link.symlink_to(binary)
    with pytest.raises(ValueError, match="non-symlink"):
        usb.prepare_bundle(link, output, username=USER, serial=SERIAL)
    assert not output.exists()
    assert state["calls"] == []


def test_existing_bundle_is_never_replaced(staging):
    binary, output, state = staging
    output.mkdir()
    (output / "keep.txt").write_text("keep")
    with pytest.raises(FileExistsError):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert (output / "keep.txt").read_text() == "keep"
    assert state["calls"] == []


def test_output_symlink_does_not_redirect_staging(staging):
    binary, output, state = staging
    existing = binary.parent / "existing"
    existing.mkdir()
    output.symlink_to(existing, target_is_directory=True)
    with pytest.raises(FileExistsError):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert list(existing.iterdir()) == []
    assert state["calls"] == []


@pytest.mark.parametrize("size", [0, 16 * 1024 * 1024 + 1])
def test_staging_refuses_out_of_bounds_binary_before_audit(staging, size):
    binary, output, state = staging
    binary.write_bytes(bytes(size))
    with pytest.raises(ValueError, match="bound"):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not output.exists()
    assert state["calls"] == []


@pytest.mark.parametrize("extra_library", ["@rpath/libusb.dylib", "/Users/someone/evil.dylib", "@loader_path/plugin.dylib"])
def test_user_writable_or_unreviewed_dynamic_dependency_is_rejected(staging, extra_library):
    binary, output, state = staging
    state["libraries"].add(extra_library)
    with pytest.raises(ValueError, match="reviewed system libraries"):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not (output / "install.sh").exists()
    assert not (output / "manifest.json").exists()


def test_runtime_search_path_is_rejected(staging):
    binary, output, state = staging
    state["load_commands"] = "cmd LC_RPATH\npath /Users/someone/lib"
    with pytest.raises(ValueError, match="search paths"):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not (output / "install.sh").exists()


@pytest.mark.parametrize("architecture", ["x86_64", "arm64 x86_64", ""])
def test_wrong_architecture_cannot_generate_installer(staging, architecture):
    binary, output, state = staging
    state["architecture"] = architecture
    with pytest.raises(ValueError, match="Apple Silicon"):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not (output / "install.sh").exists()


@pytest.mark.parametrize("failed_command", ["/usr/bin/otool", "/usr/bin/lipo", "/usr/bin/codesign", "/bin/sh",
                                            "/usr/sbin/visudo"])
def test_failed_external_audit_never_reports_a_validated_bundle(staging, failed_command):
    binary, output, state = staging
    state["failure"] = failed_command
    with pytest.raises(subprocess.CalledProcessError):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL)
    assert not (output / "manifest.json").exists()


def test_wide_policy_has_separate_helper_and_exact_explicit_mode():
    policy = usb.render_sudoers(USER, SERIAL, DIGEST, mode="wfov-binned")
    rule = policy.splitlines()[-1]
    assert rule == (f"{USER} ALL=(root) NOPASSWD: NOSETENV: sha256:{DIGEST} "
                    f"{usb.WIDE_HELPER_PATH} --serial {SERIAL} --fps 15 --depth-mode wfov-binned")
    assert usb.HELPER_PATH not in policy
    assert "*" not in policy
    assert "/bin/sh" not in policy
    assert "python" not in policy.lower()


def test_wide_installer_uses_separate_destinations_and_preserves_narrow_permission(tmp_path):
    script = usb.render_installer(BINARY, USER, SERIAL, mode="wfov-binned")
    assert f"helper='{usb.WIDE_HELPER_PATH}'" in script
    assert f"rule='{usb.WIDE_RULE_PATH}'" in script
    assert f"helper='{usb.HELPER_PATH}'" not in script
    assert f"rule='{usb.RULE_PATH}'" not in script
    assert usb.render_sudoers(USER, SERIAL, DIGEST, mode="wfov-binned") in script
    path = tmp_path / "wide_install.sh"
    path.write_text(script)
    result = subprocess.run(["/bin/sh", "-n", str(path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_staged_wide_manifest_records_explicit_mode_and_separate_destinations(staging):
    binary, output, _ = staging
    report = usb.prepare_bundle(binary, output, username=USER, serial=SERIAL, mode="wfov-binned")
    assert report["installed"] is False
    assert report["depth_mode"] == "wfov-binned"
    assert report["helper_destination"] == usb.WIDE_HELPER_PATH
    assert report["sudoers_destination"] == usb.WIDE_RULE_PATH
    assert report["allowed_command"] == [usb.WIDE_HELPER_PATH, "--serial", SERIAL, "--fps", "15",
                                         "--depth-mode", "wfov-binned"]
    assert (output / "sudoers.txt").read_text() == usb.render_sudoers(USER, SERIAL, DIGEST, mode="wfov-binned")


def test_explicit_narrow_permission_remains_identical_to_default():
    assert usb.render_sudoers(USER, SERIAL, DIGEST, mode="nfov") == usb.render_sudoers(USER, SERIAL, DIGEST)
    assert usb.render_installer(BINARY, USER, SERIAL, mode="nfov") == usb.render_installer(BINARY, USER, SERIAL)


@pytest.mark.parametrize("mode", [None, "", "wfov", "wide", "7", "WFOV-BINNED", "wfov-binned;id", "nfov\nALL"])
def test_unknown_or_injected_mode_is_refused_before_staging(staging, mode):
    binary, output, state = staging
    with pytest.raises(ValueError):
        usb.render_sudoers(USER, SERIAL, DIGEST, mode=mode)
    with pytest.raises(ValueError):
        usb.render_installer(BINARY, USER, SERIAL, mode=mode)
    with pytest.raises(ValueError):
        usb.prepare_bundle(binary, output, username=USER, serial=SERIAL, mode=mode)
    assert not output.exists()
    assert state["calls"] == []
