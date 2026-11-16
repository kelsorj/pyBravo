"""The vision service stops when it is asked to, once.

It used not to: a preview stream with nothing to send looped for ever on a
worker thread, and the interpreter waited for that thread at exit. A service
that lingers still looks alive to whoever asked it to stop, and a new one
started beside it has to fight it for the cameras.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from pybravo import vision_service
from pybravo.vision.sources.mjpeg_http import MjpegHttpSource
from tests.fakes.fake_camera_device import FakeCameraDevice

ROOT = Path(__file__).resolve().parents[1]
PICTURE = b"\xff\xd8 a picture \xff\xd9"


def payloads(*kinds):
    """A stand-in for the preview: each call gives the next payload, the last one for ever after."""
    given = [{"rgb_jpeg": PICTURE if "rgb" in kind else None, "depth_jpeg": PICTURE if "depth" in kind else None}
             for kind in kinds]
    calls = []

    def payload(force: bool = False):
        calls.append(threading.current_thread())
        return given[min(len(calls), len(given)) - 1]

    payload.calls = calls
    return payload


async def collect(stream, limit=50):
    parts = []
    async for part in stream:
        parts.append(part)
        if len(parts) >= limit:
            break
    return parts


# -- the preview streams ---------------------------------------------------------------


async def test_a_preview_stream_with_no_picture_to_send_ends_instead_of_waiting_for_one(monkeypatch):
    monkeypatch.setattr(vision_service, "_preview_payload", payloads("rgb"))      # no depth picture, as with no depth camera
    assert await asyncio.wait_for(collect(vision_service._mjpeg_stream("depth")), 2.0) == []
    # The colour stream from the same source carries on.
    parts = await asyncio.wait_for(collect(vision_service._mjpeg_stream("rgb"), limit=3), 5.0)
    assert len(parts) == 3 and all(PICTURE in part and part.startswith(b"--frame\r\n") for part in parts)


async def test_a_preview_stream_ends_when_its_pictures_stop_or_the_camera_fails(monkeypatch):
    monkeypatch.setattr(vision_service, "_preview_payload", payloads("rgb depth", "rgb depth", "rgb"))
    parts = await asyncio.wait_for(collect(vision_service._mjpeg_stream("depth")), 5.0)
    assert len(parts) == 2                                             # two pictures, then none: the stream ends

    def broken(force: bool = False):
        raise RuntimeError("the camera has gone")

    monkeypatch.setattr(vision_service, "_preview_payload", broken)
    assert await asyncio.wait_for(collect(vision_service._mjpeg_stream("rgb")), 2.0) == []


async def test_a_preview_stream_holds_no_thread_between_pictures_and_stops_when_told(monkeypatch):
    payload = payloads("rgb")
    monkeypatch.setattr(vision_service, "_preview_payload", payload)
    assert inspect.isasyncgenfunction(vision_service._mjpeg_stream)    # each wait can be interrupted
    stream = vision_service._mjpeg_stream("rgb")
    assert PICTURE in await asyncio.wait_for(anext(stream), 2.0)
    assert all(thread is not threading.main_thread() for thread in payload.calls)   # pictures are made off the loop
    waiting = asyncio.ensure_future(anext(stream))                     # now in the pause between pictures
    await asyncio.sleep(0.01)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    made = len(payload.calls)
    await asyncio.sleep(0.25)
    assert len(payload.calls) == made                                  # nothing goes on making pictures afterwards


async def test_asking_for_a_stream_that_has_nothing_to_send_is_refused_at_once(monkeypatch):
    monkeypatch.setattr(vision_service, "_preview_payload", payloads("rgb"))
    refused = await asyncio.wait_for(vision_service.stream_preview_depth(), 2.0)
    assert refused.status_code == 503 and b"No depth picture is available" in refused.body
    served = await vision_service.stream_preview()
    assert served.status_code == 200 and served.media_type.startswith("multipart/x-mixed-replace")

    def broken(force: bool = False):
        raise RuntimeError("no reference picture")

    monkeypatch.setattr(vision_service, "_preview_payload", broken)
    unavailable = await vision_service.stream_preview()
    assert unavailable.status_code == 503 and b"no reference picture" in unavailable.body


# -- a camera that has stopped answering ------------------------------------------------


def test_stopping_a_camera_that_has_gone_quiet_does_not_wait_for_it():
    with FakeCameraDevice(fps=50, stall_after=2) as camera:           # sends two pictures, then holds the line open
        source = MjpegHttpSource("side", camera.base_url, timeout_s=30.0)
        source.start()
        deadline = time.monotonic() + 5.0
        while source.status()["frames"] < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert source.status()["frames"] >= 2
        time.sleep(0.2)                                                # the reader is now waiting on a silent camera
        started = time.monotonic()
        source.stop()
        assert time.monotonic() - started < 1.0
        assert not source._thread.is_alive()                           # the reader was woken, not abandoned


# -- leaving ------------------------------------------------------------------------------


def test_an_exit_that_has_not_finished_in_time_is_forced_and_says_what_it_was_waiting_for(monkeypatch, caplog):
    left = []
    monkeypatch.setattr(vision_service.os, "_exit", left.append)
    monkeypatch.setattr(vision_service.logging, "shutdown", lambda: None)   # the test's own logging must survive
    release = threading.Event()
    stuck = threading.Thread(target=release.wait, name="slow-camera-request")
    stuck.start()
    try:
        with caplog.at_level("WARNING", logger=vision_service.logger.name):
            started = time.monotonic()
            vision_service._exit_within(0.2)
            assert left == []                                          # arming it ends nothing; the ordinary exit gets its time
            assert time.monotonic() - started < 0.1
            deadline = time.monotonic() + 5.0
            while not left and time.monotonic() < deadline:
                time.sleep(0.01)
        assert left == [0] and time.monotonic() - started >= 0.2
        assert "slow-camera-request" in caplog.text and "exiting anyway" in caplog.text
    finally:
        release.set()
        stuck.join(2.0)


def test_the_exit_timer_cannot_itself_keep_the_service_alive():
    timers = []
    original = threading.Thread

    class Recorded(original):
        def __init__(self, *args, **options):
            super().__init__(*args, **options)
            timers.append(self)

    try:
        threading.Thread = Recorded
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(vision_service.os, "_exit", lambda code: None)
            patch.setattr(vision_service.logging, "shutdown", lambda: None)
            vision_service._exit_within(0.01)
            time.sleep(0.2)
    finally:
        threading.Thread = original
    assert len(timers) == 1 and timers[0].daemon is True               # an ordinary exit takes it along


def test_the_service_run_as_a_program_exits_even_with_a_thread_that_never_finishes(tmp_path):
    """Run the module the way the launchers do, with the web server stubbed out and a thread stuck for ten minutes."""
    (tmp_path / "cameras.yaml").write_text("cameras: []\n", encoding="utf-8")
    script = ("import runpy, threading, time, uvicorn\n"
              "uvicorn.run = lambda *args, **options: None\n"
              "threading.Thread(target=time.sleep, args=(600,), name='stuck').start()\n"
              "runpy.run_module('pybravo.vision_service', run_name='__main__')\n")
    env = dict(os.environ, PYBRAVO_CAMERAS_FILE=str(tmp_path / "cameras.yaml"), PYBRAVO_LOG_DIR=str(tmp_path / "logs"))
    started = time.monotonic()
    finished = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, env=env, capture_output=True, timeout=120)
    assert finished.returncode == 0, finished.stderr.decode()
    assert time.monotonic() - started < 60.0                           # not the ten minutes the thread sleeps for


def test_calling_main_from_another_program_never_ends_that_program(monkeypatch):
    """Only the service run as its own process may force its exit; a caller of ``main`` must survive it."""
    import uvicorn

    left = []
    monkeypatch.setattr(vision_service.os, "_exit", left.append)
    monkeypatch.setattr(uvicorn, "run", lambda *args, **options: None)
    monkeypatch.setattr(vision_service, "_request_camera_access", lambda: None)
    release = threading.Event()
    stuck = threading.Thread(target=release.wait, name="someone-elses-thread")
    stuck.start()
    try:
        vision_service.main()
        time.sleep(0.3)
        assert left == []                                              # and no timer was left ticking either
        assert not any(thread.name == "exit-timer" for thread in threading.enumerate())
    finally:
        release.set()
        stuck.join(2.0)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _watch(port: int, path: str) -> socket.socket:
    """Open a stream and leave it open, as a page watching it does."""
    viewer = socket.create_connection(("127.0.0.1", port), timeout=5.0)
    viewer.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("ascii"))
    viewer.recv(1024)
    return viewer


@pytest.mark.skipif(os.name == "nt", reason="an interrupt cannot be sent to one process on Windows")
def test_the_service_exits_on_one_interrupt_while_its_streams_are_being_watched(tmp_path):
    port = _free_port()
    cameras = tmp_path / "cameras.yaml"
    cameras.write_text("cameras:\n- id: pattern\n  kind: synthetic\n  name: Test pattern\n  fps: 20\n", encoding="utf-8")
    env = dict(os.environ, PYBRAVO_VISION_SERVICE_URL=f"http://127.0.0.1:{port}", PYBRAVO_CAMERAS_FILE=str(cameras),
               PYBRAVO_CAMERA_CALIBRATION_FILE=str(tmp_path / "calibration.yaml"),
               PYBRAVO_VISION_REFERENCE_DIR=str(tmp_path / "reference"), PYBRAVO_LOG_DIR=str(tmp_path / "logs"))
    service = subprocess.Popen([sys.executable, "-B", "-m", "pybravo.vision_service"], cwd=ROOT, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    viewers = []
    try:
        deadline = time.monotonic() + 40.0
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/cameras", timeout=1.0).read()
                break
            except OSError:
                assert service.poll() is None, "the service did not start"
                assert time.monotonic() < deadline, "the service did not answer"
                time.sleep(0.1)
        # A camera's live stream, and both of the older preview streams, whether or not they have a picture.
        for path in ("/cameras/pattern/stream", "/stream", "/stream/depth"):
            viewers.append(_watch(port, path))
        time.sleep(0.5)
        started = time.monotonic()
        service.send_signal(signal.SIGINT)
        try:
            service.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            pytest.fail("the service was still running 15 s after one interrupt")
        assert time.monotonic() - started < 8.0
        assert service.returncode == 0
    finally:
        for viewer in viewers:
            viewer.close()
        if service.poll() is None:
            service.kill()
            service.wait(timeout=10.0)
