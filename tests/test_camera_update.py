"""Sending firmware to a camera over the network: the password stays out of sight, and nothing is sent blind."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SECRET = "correct-horse-battery"


def _script():
    spec = importlib.util.spec_from_file_location("camera_update", ROOT / "scripts" / "camera_update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def secrets_file(folder, password):
    path = folder / "secrets.h"
    path.write_text('#pragma once\n#define WIFI_SSID "lab"\n#define WIFI_PASSWORD "not-this-one"\n'
                    f'// #define OTA_PASSWORD "commented-out"\n#define OTA_PASSWORD "{password}"\n', encoding="utf-8")
    return path


@pytest.fixture
def script(tmp_path, monkeypatch):
    """The script with a camera that answers, a tool that exists, and a build already made."""
    module = _script()
    monkeypatch.delenv(module.PASSWORD_VARIABLE, raising=False)
    tool = tmp_path / "espota.py"
    tool.write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "sending_tool", lambda: tool)
    monkeypatch.setattr(module, "camera_info", lambda address, timeout_s=3.0: {"name": "xiaocam-test", "firmware": "2.0.0", "ota": True})
    monkeypatch.setattr(module, "wait_for_camera", lambda address, limit_s=60.0: {"firmware": "2.1.0"})
    build = tmp_path / "build"
    build.mkdir()
    module.firmware_file(build).write_bytes(b"firmware" * 1000)
    module.build_folder = build
    return module


def test_the_password_comes_from_the_secrets_file_or_the_environment(tmp_path, monkeypatch):
    module = _script()
    monkeypatch.delenv(module.PASSWORD_VARIABLE, raising=False)
    assert module.update_password(secrets_file(tmp_path, SECRET)) == SECRET        # not the WiFi one, not the commented one
    assert module.update_password(secrets_file(tmp_path, "")) == ""
    assert module.update_password(tmp_path / "missing.h") == ""
    monkeypatch.setenv(module.PASSWORD_VARIABLE, "from-the-environment")
    assert module.update_password(secrets_file(tmp_path, SECRET)) == "from-the-environment"


def test_a_tools_output_is_shown_without_the_password():
    module = _script()
    assert module.without(f"Authenticating with {SECRET}... OK", SECRET) == "Authenticating with [hidden]... OK"
    assert module.without("nothing secret here", "") == "nothing secret here"


def test_nothing_is_sent_without_a_password(script, tmp_path, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(script.subprocess, "run", lambda *args, **options: sent.append(args))
    code = script.main(["192.168.2.2", "--no-build", "--secrets", str(secrets_file(tmp_path, "")),
                        "--build-folder", str(script.build_folder)])
    assert code == 2 and sent == []
    assert "No update password" in capsys.readouterr().err


def test_the_built_firmware_is_sent_and_the_password_never_reaches_the_screen(script, tmp_path, monkeypatch, capsys):
    calls = []

    def fake_run(command, **options):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=f"Sending invitation\nAuthenticating with {SECRET}\nUploading 100%\n",
                                           stderr="")

    monkeypatch.setattr(script.subprocess, "run", fake_run)
    code = script.main(["192.168.2.2", "--no-build", "--secrets", str(secrets_file(tmp_path, SECRET)),
                        "--build-folder", str(script.build_folder)])
    shown = capsys.readouterr()
    assert code == 0 and len(calls) == 1
    assert f"--auth={SECRET}" in calls[0] and "192.168.2.2" in calls[0]            # the tool is given it...
    assert SECRET not in shown.out and SECRET not in shown.err                      # ...and nobody is shown it
    assert "The camera is running 2.1.0." in shown.out


def test_a_refused_update_is_reported_with_the_tools_own_words_and_no_password(script, tmp_path, monkeypatch, capsys):
    def fake_run(command, **options):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr=f"Authentication Failed for {SECRET}\n")

    monkeypatch.setattr(script.subprocess, "run", fake_run)
    code = script.main(["192.168.2.2", "--no-build", "--secrets", str(secrets_file(tmp_path, SECRET)),
                        "--build-folder", str(script.build_folder)])
    shown = capsys.readouterr()
    assert code == 1 and "did not take the update" in shown.err and "Authentication Failed" in shown.err
    assert SECRET not in shown.err


def test_nothing_is_sent_to_a_camera_that_is_absent_or_cannot_take_updates(script, tmp_path, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(script.subprocess, "run", lambda *args, **options: sent.append(args))
    arguments = ["192.168.2.2", "--no-build", "--secrets", str(secrets_file(tmp_path, SECRET)),
                 "--build-folder", str(script.build_folder)]
    monkeypatch.setattr(script, "camera_info", lambda address, timeout_s=3.0: None)
    assert script.main(arguments) == 1 and "No camera answers" in capsys.readouterr().err
    monkeypatch.setattr(script, "camera_info", lambda address, timeout_s=3.0: {"firmware": "2.0.0", "ota": False})
    assert script.main(arguments) == 1 and "does not accept updates over the network" in capsys.readouterr().err
    # Older firmware does not say either way; it is given the chance.
    assert sent == []


def test_sending_needs_a_build_and_says_so(script, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(script.subprocess, "run", lambda *args, **options: pytest.fail("nothing should be run"))
    empty = tmp_path / "no-build-here"
    code = script.main(["192.168.2.2", "--no-build", "--secrets", str(secrets_file(tmp_path, SECRET)),
                        "--build-folder", str(empty)])
    assert code == 1 and "No built firmware" in capsys.readouterr().err


def test_an_update_that_is_sent_but_never_answered_is_not_called_done(script, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(script.subprocess, "run",
                        lambda command, **options: subprocess.CompletedProcess(command, 0, stdout="Uploading 100%\n", stderr=""))
    monkeypatch.setattr(script, "wait_for_camera", lambda address, limit_s=60.0: None)
    code = script.main(["192.168.2.2", "--no-build", "--secrets", str(secrets_file(tmp_path, SECRET)),
                        "--build-folder", str(script.build_folder)])
    assert code == 1 and "has not answered since" in capsys.readouterr().err


def test_the_firmware_source_holds_no_credentials_and_takes_updates_only_with_a_password():
    sketch = (ROOT / "firmware" / "xiao_esp32s3_cam" / "xiao_esp32s3_cam.ino").read_text(encoding="utf-8")
    example = (ROOT / "firmware" / "xiao_esp32s3_cam" / "secrets.h.example").read_text(encoding="utf-8")
    assert '#include "secrets.h"' in sketch
    assert "#define WIFI_PASSWORD" not in sketch and "#define OTA_PASSWORD" not in sketch
    assert 'if (strlen(OTA_PASSWORD) > 0)' in sketch                   # no password, no updates over the network
    assert '#define OTA_PASSWORD ""' in example                        # and the example ships without one
