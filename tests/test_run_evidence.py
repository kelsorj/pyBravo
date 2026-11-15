"""Pictures and incident clips collected for a run.

Two things are protected here. Evidence is honest: the right frame, from the
right kind of camera, with its distance from the moment recorded. And it is
harmless: a slow or absent vision service costs the run nothing.
"""

import asyncio
import json
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from pybravo.runs.evidence import EvidenceCollector, cameras_for
from pybravo.runs.recorder import RunRecorder
from pybravo.runs.session import RunSession, start_session
from pybravo.runs.store import RunStore
from pybravo.vision import hub_api
from pybravo.vision.config import CameraConfig
from pybravo.vision.hub import CameraHub
from pybravo.vision.mjpeg import format_part
from pybravo.vision.sources.base import CameraSource
from pybravo.vision_client import VisionServiceError
from tests.fakes.fake_camera_device import frame_jpeg, frame_seq


class FakeVision:
    """Answers the three calls the collector makes, with faults on request."""

    def __init__(self, cameras=None):
        self.cameras = cameras if cameras is not None else [{"id": "side", "kind": "synthetic", "enabled": True}]
        self.down = False
        self.delay_s = 0.0
        self.frozen_seq = None
        self.calls = []
        self._seq = 0

    def _answer(self, path):
        self.calls.append(path)
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.down:
            raise VisionServiceError("Vision service unavailable at http://127.0.0.1:8101")

    def request_json(self, path, method="GET", timeout=5.0):
        self._answer(path)
        return {"cameras": self.cameras}

    def request_raw(self, path, timeout=5.0):
        self._answer(path)
        query = {key: values[0] for key, values in parse_qs(urlsplit(path).query).items()}
        if "/frame" in path:
            self._seq += 1
            seq = self.frozen_seq if self.frozen_seq is not None else self._seq
            at = float(query["at"])
            return frame_jpeg(seq), "image/jpeg", {"X-Frame-Seq": str(seq), "X-Captured-At": f"{at + 0.02:.6f}"}
        start, end = float(query["start"]), float(query["end"])
        body, moment, seq = b"", start, 1000
        while moment <= end:
            body += format_part(frame_jpeg(seq), b"edge", {"X-Seq": str(seq), "X-Timestamp": f"{moment:.6f}"})
            moment, seq = moment + 0.1, seq + 1
        return body, "multipart/mixed;boundary=edge", {}


def _collector(tmp_path, vision, mode="simulate", **options):
    store = RunStore(tmp_path)
    recorder = RunRecorder(store.create(kind="workflow", mode=mode))
    announced = []
    collector = EvidenceCollector(recorder, lambda: vision, mode=mode, emit=announced.append, **options)
    recorder.add_listener(collector.on_event)
    return store, recorder, collector, announced


def _finish(recorder, collector):
    done = threading.Event()
    collector.finish(then=done.set)
    assert done.wait(10)
    recorder.close()


def _evidence(store, run_id, kind=None):
    return [event for event in store.events(run_id)
            if event["type"].startswith("workflow:evidence") and (kind is None or event.get("kind") == kind)]


def test_a_real_camera_never_stands_in_for_a_simulated_run_or_a_drawn_one_for_a_real_run():
    cameras = [
        {"id": "side", "kind": "mjpeg_http", "enabled": True},
        {"id": "top", "kind": "uvc", "enabled": False},
        {"id": "depth", "kind": "orbbec"},
        {"id": "pattern", "kind": "synthetic", "enabled": True},
        {"id": "replay", "kind": "replay", "enabled": True},
        {"id": "still", "kind": "static", "enabled": False},
    ]
    assert cameras_for("execute", cameras) == ["side", "depth"]
    assert cameras_for("simulate", cameras) == ["pattern", "replay"]
    assert cameras_for("execute", []) == []


def test_each_step_gets_a_picture_when_it_starts_and_when_it_ends(tmp_path):
    vision = FakeVision()
    store, recorder, collector, announced = _collector(tmp_path, vision)
    start = recorder.record({"type": "workflow:node_start", "node_id": 4, "task_name": "liquid/Aspirate"})
    recorder.record({"type": "workflow:positions", "positions": {"Z": 1.0}})
    end = recorder.record({"type": "workflow:node_complete", "node_id": 4, "status": "ok"})
    _finish(recorder, collector)

    pictures = _evidence(store, recorder.run_id, "snapshot")
    assert [(p["phase"], p["node_id"], p["task_name"], p["camera"], p["for_seq"]) for p in pictures] == [
        ("start", 4, "liquid/Aspirate", "side", start["run_seq"]),
        ("end", 4, "liquid/Aspirate", "side", end["run_seq"]),
    ]
    assert [p["file"] for p in pictures] == ["frames/000001-side.jpg", "frames/000003-side.jpg"]
    assert all(p["offset_ms"] == 20 for p in pictures)                         # how far the frame is from the moment
    assert frame_seq(store.file(recorder.run_id, pictures[0]["file"]).read_bytes()) == 1
    assert [event["run_seq"] for event in announced] == [p["run_seq"] for p in pictures]   # sent on to the page
    assert store.get(recorder.run_id)["evidence"] == {"snapshots": 2, "clips": 0, "missed": 0}
    # The moment asked for is the event's own time, not when the collector got to it.
    asked = parse_qs(urlsplit(vision.calls[1]).query)
    assert float(asked["at"][0]) == pytest.approx(start["run_time"], abs=1e-3)


def test_the_end_of_a_run_gets_one_picture_not_two(tmp_path):
    store, recorder, collector, _ = _collector(tmp_path, FakeVision())
    recorder.record({"type": "workflow:node_start", "node_id": 5, "task_name": "flow/End"})
    recorder.record({"type": "workflow:node_complete", "node_id": 5, "status": "ok"})
    _finish(recorder, collector)
    assert [(p["phase"], p["task_name"]) for p in _evidence(store, recorder.run_id, "snapshot")] == [("start", "flow/End")]


def test_the_same_frame_is_stored_once(tmp_path):
    vision = FakeVision()
    vision.frozen_seq = 77
    store, recorder, collector, _ = _collector(tmp_path, vision)
    for node in (1, 2, 3):
        recorder.record({"type": "workflow:node_start", "node_id": node, "task_name": "flow/Loop"})
    _finish(recorder, collector)
    pictures = _evidence(store, recorder.run_id, "snapshot")
    assert len(pictures) == 3 and {p["file"] for p in pictures} == {"frames/000001-side.jpg"}
    assert len(list((store.root / recorder.run_id / "frames").iterdir())) == 1


def test_a_failure_gets_a_picture_and_a_clip_of_before_and_after(tmp_path):
    vision = FakeVision()
    store, recorder, collector, announced = _collector(tmp_path, vision, clip_before_s=1.0, clip_after_s=0.3)
    recorder.record({"type": "workflow:node_start", "node_id": 9, "task_name": "tips/TipsOn"})
    failure = recorder.record({"type": "engine:step_error", "task": "Tips On", "step": "press",
                               "error": "Tip pickup force not reached"})
    time.sleep(0.1)
    # The operator aborts: a second failure inside the same clip must not start another.
    recorder.record({"type": "workflow:task_aborted", "node_id": 9, "error": "aborted"})
    deadline = time.time() + 5
    while not _evidence(store, recorder.run_id, "clip") and time.time() < deadline:
        time.sleep(0.05)
    _finish(recorder, collector)

    clips = _evidence(store, recorder.run_id, "clip")
    assert len(clips) == 1
    clip = clips[0]
    assert clip["for_seq"] == failure["run_seq"] and clip["camera"] == "side"
    index = json.loads(store.file(recorder.run_id, clip["file"]).read_text())
    times = [frame["captured_at"] for frame in index["frames"]]
    assert times == sorted(times) and len(set(times)) == len(times)            # in order, none twice
    assert times[0] == pytest.approx(failure["run_time"] - 1.0, abs=0.05)      # reaches back before it
    assert times[-1] > failure["run_time"] + 0.2                               # and on past it
    assert index["incident_at"] == pytest.approx(failure["run_time"], abs=1e-3)
    assert all(store.file(recorder.run_id, frame["file"]).is_file() for frame in index["frames"])
    incident_pictures = [p for p in _evidence(store, recorder.run_id, "snapshot") if p["phase"] == "incident"]
    assert len(incident_pictures) == 2 and clip in announced


def test_a_run_ending_right_after_a_failure_keeps_the_clip_it_has(tmp_path):
    vision = FakeVision()
    store, recorder, collector, _ = _collector(tmp_path, vision, clip_before_s=1.0, clip_after_s=30.0)
    recorder.record({"type": "workflow:error", "error": "Checkpoint capture failed"})
    started = time.perf_counter()
    _finish(recorder, collector)
    assert time.perf_counter() - started < 3            # it does not sit out the 30 seconds
    assert len(_evidence(store, recorder.run_id, "clip")) == 1


def test_an_unreachable_vision_service_costs_the_run_nothing_and_is_recorded_once(tmp_path):
    vision = FakeVision()
    vision.down = True
    store, recorder, collector, _ = _collector(tmp_path, vision, camera_refresh_s=0.0)
    started = time.perf_counter()
    for node in range(50):
        recorder.record({"type": "workflow:node_start", "node_id": node, "task_name": "liquid/Dispense"})
    assert time.perf_counter() - started < 0.2
    _finish(recorder, collector)
    gaps = [event for event in store.events(recorder.run_id) if event["type"] == "workflow:evidence_gap"]
    assert len(gaps) == 1 and gaps[0]["camera"] == "*" and "unavailable" in gaps[0]["reason"]
    assert not _evidence(store, recorder.run_id, "snapshot")


def test_one_gap_per_camera_outage_and_a_note_when_it_ends(tmp_path):
    class OneCameraDown(FakeVision):
        broken = True

        def request_raw(self, path, timeout=5.0):
            if self.broken and "/cameras/side/" in path:
                self.calls.append(path)
                raise VisionServiceError("Camera side has no recent frame")
            return super().request_raw(path, timeout)

    vision = OneCameraDown([{"id": "side", "kind": "synthetic"}, {"id": "top", "kind": "synthetic"}])
    store, recorder, collector, _ = _collector(tmp_path, vision)
    for node in (1, 2, 3):
        recorder.record({"type": "workflow:node_start", "node_id": node, "task_name": "liquid/Mix"})
    deadline = time.time() + 5
    while collector.counts["snapshots"] < 3 and time.time() < deadline:
        time.sleep(0.01)
    vision.broken = False
    recorder.record({"type": "workflow:node_start", "node_id": 4, "task_name": "liquid/Mix"})
    _finish(recorder, collector)

    notes = [(event["type"], event["camera"]) for event in store.events(recorder.run_id)
             if event["type"] in {"workflow:evidence_gap", "workflow:evidence_resumed"}]
    assert notes == [("workflow:evidence_gap", "side"), ("workflow:evidence_resumed", "side")]
    by_camera = {}
    for picture in _evidence(store, recorder.run_id, "snapshot"):
        by_camera.setdefault(picture["camera"], []).append(picture["node_id"])
    assert by_camera == {"top": [1, 2, 3, 4], "side": [4]}        # the working camera never missed one


def test_a_slow_vision_service_does_not_slow_the_run(tmp_path):
    """The run's own thread only queues work. Its time is the same with the cameras fast, slow or gone."""
    def run_time(vision):
        store, recorder, collector, _ = _collector(tmp_path / str(id(vision)), vision)
        started = time.perf_counter()
        for node in range(100):
            recorder.record({"type": "workflow:node_start", "node_id": node, "task_name": "liquid/Aspirate"})
            recorder.record({"type": "engine:step_error", "task": "Aspirate", "step": "plunge", "error": "x"})
            recorder.record({"type": "workflow:node_complete", "node_id": node, "status": "ok"})
        elapsed = time.perf_counter() - started
        collector.finish()
        return elapsed

    fast = FakeVision()
    slow = FakeVision()
    slow.delay_s = 0.5
    gone = FakeVision()
    gone.down = True
    assert run_time(fast) < 0.2 and run_time(slow) < 0.2 and run_time(gone) < 0.2


def test_pictures_too_late_to_be_true_are_skipped_not_faked(tmp_path):
    vision = FakeVision()
    store, recorder, collector, _ = _collector(tmp_path, vision, buffer_s=25.0)
    collector.on_event({"type": "workflow:node_start", "node_id": 1, "task_name": "liquid/Aspirate",
                        "run_seq": 1, "run_time": time.time() - 60})       # the cameras no longer hold this moment
    _finish(recorder, collector)
    assert collector.counts == {"snapshots": 0, "clips": 0, "missed": 1}
    assert not any("/frame" in call for call in vision.calls)


def test_a_backlog_is_capped_by_dropping_pictures_never_incidents(tmp_path):
    vision = FakeVision()
    vision.delay_s = 0.2
    store, recorder, collector, _ = _collector(tmp_path, vision, max_backlog=5, clip_after_s=0.1)
    for node in range(40):
        recorder.record({"type": "workflow:node_start", "node_id": node, "task_name": "liquid/Aspirate"})
    recorder.record({"type": "workflow:error", "error": "stopped"})
    assert collector.counts["missed"] >= 30
    _finish(recorder, collector)
    assert len(_evidence(store, recorder.run_id, "clip")) == 1


# -- against the real camera hub ----------------------------------------------


class TickingSource(CameraSource):
    kind = "synthetic"

    def __init__(self, config):
        super().__init__(config.id, name=config.name, roles=config.roles)

    def _pump(self):
        while not self._stop.is_set():
            self._publish(frame_jpeg(self._seq + 1))
            self._stop.wait(0.01)


class HubClient:
    """Calls the hub's own route functions, as the HTTP client would."""

    def request_json(self, path, method="GET", timeout=5.0):
        return asyncio.run(hub_api.list_cameras())

    def request_raw(self, path, timeout=5.0):
        parts = urlsplit(path)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        camera_id, route = parts.path.split("/")[2:4]
        if route == "frame":
            response = asyncio.run(hub_api.camera_frame(camera_id, at=float(query["at"]),
                                                        wait_ms=int(query["wait_ms"]),
                                                        max_stale_ms=int(query["max_stale_ms"])))
        else:
            response = asyncio.run(hub_api.camera_clip(camera_id, start=float(query["start"]),
                                                       end=float(query["end"])))
        return response.body, response.media_type, dict(response.headers)


@pytest.fixture
def hub():
    hub = CameraHub([CameraConfig("side", "synthetic")], factory=TickingSource)
    hub.start()
    hub_api.set_hub(hub)
    deadline = time.time() + 3
    while len(hub.get("side").ring) < 30 and time.time() < deadline:
        time.sleep(0.01)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


def test_a_recorded_run_against_the_real_hub_has_pictures_near_each_moment_and_a_clip(tmp_path, hub):
    store = RunStore(tmp_path)
    session = RunSession(store, {"kind": "workflow", "mode": "simulate", "workflow_name": "Trial"},
                         vision_client=HubClient)
    session.evidence._clip_before_s, session.evidence._clip_after_s = 0.2, 0.2
    session.record({"type": "workflow:start"})
    for node in (1, 2):
        session.record({"type": "workflow:node_start", "node_id": node, "task_name": "liquid/Aspirate"})
        time.sleep(0.05)
        session.record({"type": "workflow:node_complete", "node_id": node, "status": "ok"})
    session.record({"type": "engine:step_error", "task": "Aspirate", "step": "plunge", "error": "stall"})
    time.sleep(0.3)
    session.record({"type": "workflow:complete", "status": "aborted"})
    session.finish()
    session.wait_closed(10)

    record = store.get(session.run_id)
    assert record["status"] == "aborted" and not store.is_active(session.run_id)
    assert record["evidence"]["snapshots"] == 5 and record["evidence"]["clips"] == 1
    pictures = _evidence(store, session.run_id, "snapshot")
    assert all(0 <= picture["offset_ms"] < 150 for picture in pictures)        # the frame at or just after the moment
    clip = _evidence(store, session.run_id, "clip")[0]
    index = json.loads(store.file(session.run_id, clip["file"]).read_text())
    assert len(index["frames"]) >= 20
    numbers = [frame_seq(store.file(session.run_id, frame["file"]).read_bytes()) for frame in index["frames"]]
    assert numbers == sorted(numbers) and len(set(numbers)) == len(numbers)


def test_hub_clip_route_returns_buffered_frames_in_order_and_thins_a_long_one(hub):
    now = time.time()
    response = asyncio.run(hub_api.camera_clip("side", start=now - 0.2, end=now))
    count = int(response.headers["X-Frame-Count"])
    assert 5 <= count <= 40 and response.media_type.startswith("multipart/mixed")
    thinned = asyncio.run(hub_api.camera_clip("side", start=now - 0.3, end=now, max_frames=4))
    assert thinned.headers["X-Frame-Count"] == "4"
    for start, end in ((now, now - 1), (now - 500, now)):
        with pytest.raises(hub_api.HTTPException) as refused:
            asyncio.run(hub_api.camera_clip("side", start=start, end=end))
        assert refused.value.status_code == 400


def test_a_run_that_cannot_be_recorded_still_runs(tmp_path):
    blocked = tmp_path / "file-not-folder"
    blocked.write_text("in the way")
    assert start_session(RunStore(blocked), {"kind": "workflow", "mode": "simulate"}) is None

    session = start_session(RunStore(tmp_path / "runs"), {"kind": "workflow", "mode": "simulate"})
    assert session is not None and session.evidence is None        # no vision service configured: events only
    session.record({"type": "workflow:complete", "status": "ok"})
    session.finish()
    session.finish()                                               # finishing twice is harmless
    session.wait_closed(5)
    assert RunStore(tmp_path / "runs").get(session.run_id)["status"] == "completed"
