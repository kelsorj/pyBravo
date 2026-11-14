"""Camera sources: each way of getting frames, run against fakes."""

import time
import types

import pytest

from pybravo.vision.config import CameraConfig
from pybravo.vision.sources import CameraError, create_source
from pybravo.vision.sources.base import CameraSource
from pybravo.vision.sources.mjpeg_http import MjpegHttpSource
from tests.fakes.fake_camera_device import FRAME_HEIGHT, FRAME_WIDTH, FakeCameraDevice, frame_seq


def _wait_for(predicate, timeout_s=3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def running():
    """Start sources and always stop them, whatever the test does."""
    started = []

    def start(source):
        started.append(source)
        source.start()
        return source

    yield start
    for source in started:
        source.stop()


# -- base behaviour --------------------------------------------------------


class _Scripted(CameraSource):
    kind = "scripted"

    def __init__(self, script):
        super().__init__("scripted")
        self.script = list(script)
        self.connections = 0

    def _pump(self):
        self.connections += 1
        step = self.script.pop(0) if self.script else "idle"
        if step == "fail":
            raise RuntimeError("boom")
        if step == "frames":
            for _ in range(3):
                self._publish(b"\xff\xd8frame")
            return
        self._stop.wait()


def test_source_reconnects_after_a_failure_and_reports_the_error(running, monkeypatch):
    monkeypatch.setattr("pybravo.vision.sources.base._FIRST_RETRY_S", 0.01)
    source = running(_Scripted(["fail", "frames", "idle"]))

    assert _wait_for(lambda: source.connections >= 3)
    status = source.status()
    assert status["frames"] == 3 and status["reconnects"] >= 2
    assert status["id"] == "scripted" and status["kind"] == "scripted"
    assert source.ring.latest().seq == 3


def test_source_status_before_any_frame_and_default_still_and_control():
    source = _Scripted([])
    status = source.status()
    assert status["connected"] is False and status["frames"] == 0 and status["width"] is None
    assert status["last_frame_age_s"] is None
    with pytest.raises(CameraError):
        source.still()
    with pytest.raises(CameraError):
        source.control("quality", "10")


def test_capture_time_is_never_later_than_arrival():
    source = _Scripted([])
    frame = source._publish(b"\xff\xd8x", captured_at=time.time() + 60)
    assert frame.captured_at == frame.received_at
    earlier = source._publish(b"\xff\xd8x", captured_at=time.time() - 1.0)
    assert earlier.captured_at < earlier.received_at and earlier.seq == frame.seq + 1


# -- network camera --------------------------------------------------------


def test_network_camera_reads_the_stream_and_lines_up_the_camera_clock(running):
    with FakeCameraDevice(fps=200) as camera:
        source = running(MjpegHttpSource("side", camera.base_url, name="Side", roles=["head_side"]))
        assert _wait_for(lambda: source.status()["frames"] >= 5)

        frame = source.ring.latest()
        assert frame.size == (FRAME_WIDTH, FRAME_HEIGHT)
        assert frame.camera_seq == frame_seq(frame.jpeg) and frame.camera_time is not None
        # The camera's clock starts near zero; the estimate puts the frame within a moment of now.
        assert abs(frame.captured_at - time.time()) < 1.0 and frame.captured_at <= frame.received_at

        status = source.status()
        assert status["connected"] and status["api"] == 2 and status["transport"] == "http"
        assert status["clock_offset_known"] and status["roles"] == ["head_side"] and status["fps"] > 5


def test_network_camera_works_with_a_version_one_camera(running):
    with FakeCameraDevice(api=1, fps=200) as camera:
        source = running(MjpegHttpSource("old", camera.base_url, stream_url=camera.stream_url))
        assert _wait_for(lambda: source.status()["frames"] >= 3)

        frame = source.ring.latest()
        assert frame.camera_seq is None and frame.camera_time is None
        assert frame.captured_at == frame.received_at
        assert source.status()["api"] == 1 and source.status()["clock_offset_known"] is False
        with pytest.raises(CameraError):
            source.control("quality", "20")


def test_network_camera_reconnects_when_the_stream_drops(running, monkeypatch):
    monkeypatch.setattr("pybravo.vision.sources.base._FIRST_RETRY_S", 0.01)
    with FakeCameraDevice(fps=300, drop_after=4) as camera:
        source = running(MjpegHttpSource("side", camera.base_url))
        assert _wait_for(lambda: camera.stream_connections >= 3)
        assert source.status()["frames"] >= 8 and source.status()["reconnects"] >= 2


def test_network_camera_reclaims_the_stream_from_another_reader(running, monkeypatch):
    import urllib.request

    monkeypatch.setattr("pybravo.vision.sources.base._FIRST_RETRY_S", 0.01)
    with FakeCameraDevice(fps=200) as camera:
        squatter = urllib.request.urlopen(camera.stream_url, timeout=3)
        try:
            source = running(MjpegHttpSource("side", camera.base_url, timeout_s=0.3))
            assert _wait_for(lambda: source.status()["frames"] >= 3, timeout_s=5.0)
            assert camera.kicks >= 1
        finally:
            squatter.close()


def test_network_camera_reports_an_unreachable_camera_without_raising(running, monkeypatch):
    monkeypatch.setattr("pybravo.vision.sources.base._FIRST_RETRY_S", 0.01)
    source = running(MjpegHttpSource("gone", "http://127.0.0.1:9", timeout_s=0.3))
    assert _wait_for(lambda: source.status()["last_error"] is not None)
    assert source.status()["connected"] is False and source.ring.latest() is None


def test_network_camera_still_and_control_go_to_the_camera(running):
    with FakeCameraDevice(fps=100) as camera:
        source = running(MjpegHttpSource("side", camera.base_url))
        assert _wait_for(lambda: source.status()["frames"] >= 1)

        still = source.still(framesize="uxga")
        assert still.size == (FRAME_WIDTH, FRAME_HEIGHT) and still.camera_seq is not None
        assert still.seq > 0 and still not in source.ring.window(0, 1e12)

        assert source.control("quality", "20")["quality"] == 20
        assert ("quality", "20") in camera.control_calls


def test_network_camera_can_read_udp_video(running):
    with FakeCameraDevice(fps=200) as camera:
        source = running(MjpegHttpSource("side", camera.base_url, transport="udp", udp_port=camera.udp_port))
        assert _wait_for(lambda: source.status()["frames"] >= 5)
        assert source.status()["transport"] == "udp"
        assert camera.stream_connections == 0 and camera.udp_frames_sent >= 5


def test_stopping_a_network_camera_is_prompt(running):
    with FakeCameraDevice(fps=5) as camera:
        source = MjpegHttpSource("side", camera.base_url)
        source.start()
        assert _wait_for(lambda: source.status()["frames"] >= 1)
        started = time.monotonic()
        source.stop()
        assert time.monotonic() - started < 2.0
        assert source.status()["connected"] is False


# -- local and playback cameras -------------------------------------------


cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")


def test_usb_camera_encodes_frames_and_releases_the_device(running, monkeypatch):
    opened = []

    class FakeCapture:
        def __init__(self, device, backend):
            self.device, self.released, self.props = device, False, {}
            opened.append(self)

        def isOpened(self):  # noqa: N802 - OpenCV naming
            return True

        def set(self, prop, value):
            self.props[prop] = value

        def read(self):
            return True, np.full((48, 64, 3), 120, np.uint8)

        def release(self):
            self.released = True

    monkeypatch.setattr(cv2, "VideoCapture", FakeCapture)
    source = running(create_source(CameraConfig("top", "uvc", options={"device": 2, "width": 64, "fps": 100})))
    assert _wait_for(lambda: source.status()["frames"] >= 3)

    assert source.ring.latest().size == (64, 48)
    assert opened[0].device == 2 and opened[0].props[cv2.CAP_PROP_FRAME_WIDTH] == 64
    assert source.status()["device"] == 2
    source.stop()
    assert opened[0].released


def test_usb_camera_that_will_not_open_is_an_error_not_a_crash(running, monkeypatch):
    monkeypatch.setattr("pybravo.vision.sources.base._FIRST_RETRY_S", 0.01)
    closed = types.SimpleNamespace(isOpened=lambda: False, release=lambda: None)
    monkeypatch.setattr(cv2, "VideoCapture", lambda device, backend: closed)
    source = running(create_source(CameraConfig("top", "uvc", options={"device": 0})))
    assert _wait_for(lambda: "could not be opened" in (source.status()["last_error"] or ""))


def test_depth_camera_publishes_colour_and_keeps_the_depth_frame(running):
    from pybravo.vision.camera import CameraFrame
    from pybravo.vision.sources.orbbec import OrbbecSource

    class FakeDepthCamera:
        closed = False

        def open(self):
            pass

        def capture(self):
            return CameraFrame(np.full((30, 40, 3), 90, np.uint8), np.full((30, 40), 800, np.uint16), time.time())

        def close(self):
            FakeDepthCamera.closed = True

    source = running(OrbbecSource("depth", fps=200, camera_factory=FakeDepthCamera))
    assert _wait_for(lambda: source.status()["frames"] >= 2)
    assert source.ring.latest().size == (40, 30)
    assert source.latest_camera_frame().depth[0, 0] == 800 and source.status()["depth"] is True
    source.stop()
    assert FakeDepthCamera.closed


def test_static_replay_and_synthetic_cameras(running, tmp_path):
    for index in range(3):
        cv2.imwrite(str(tmp_path / f"frame_{index}.jpg"), np.full((20, 30, 3), 40 * index, np.uint8))
    (tmp_path / "notes.txt").write_text("not a frame")

    static = running(create_source(CameraConfig("still", "static", options={"path": str(tmp_path / "frame_1.jpg"),
                                                                           "fps": 100})))
    replay = running(create_source(CameraConfig("replay", "replay", options={"path": str(tmp_path), "fps": 200})))
    pattern = running(create_source(CameraConfig("pattern", "synthetic", name="Test",
                                                 options={"width": 160, "height": 120, "fps": 100})))

    assert _wait_for(lambda: all(s.status()["frames"] >= 4 for s in (static, replay, pattern)))
    assert static.ring.latest().size == (30, 20) and replay.ring.latest().size == (30, 20)
    assert pattern.ring.latest().size == (160, 120)
    first, second = pattern.ring.window(0, 1e12)[:2]
    assert first.jpeg != second.jpeg                       # the pattern moves


def test_factory_rejects_incomplete_or_unknown_cameras():
    with pytest.raises(ValueError, match="needs a url"):
        create_source(CameraConfig("a", "mjpeg_http"))
    with pytest.raises(ValueError, match="needs a path"):
        create_source(CameraConfig("b", "replay"))
    with pytest.raises(ValueError, match="unknown kind"):
        create_source(CameraConfig("c", "telepathy"))
