"""Depth previews preserve sensor geometry and share freshly encoded frames."""

from dataclasses import replace

import numpy as np
import pytest

from pybravo.vision.camera import CameraFrame


@pytest.fixture
def depth_frame():
    return CameraFrame(
        color=np.full((2, 3, 3), 255, np.uint8),
        depth=np.array([[100, 200, 0], [300, 400, 500]], np.uint16),
        timestamp=1234.0,
        depth_raw=np.array([[400, 800, 0], [1200, 1600, 2000]], np.uint16),
        native_depth_raw=np.array([[0, 40, 80, 160], [240, 320, 400, 480]], np.uint16),
        depth_scale_m=0.00025,
        depth_intrinsics={"width": 3, "height": 2, "fx": 3.0, "fy": 2.0, "ppx": 1.0, "ppy": 0.5},
        native_depth_intrinsics={"width": 4, "height": 2, "fx": 2.0, "fy": 2.0, "ppx": 1.5, "ppy": 0.5},
        depth_aligned_to_color=True,
    )


def test_native_preview_keeps_entire_depth_sensor_raster(depth_frame):
    native = depth_frame.depth_colorized(native=True)
    aligned = depth_frame.depth_colorized()

    assert native.shape == (2, 4, 3)
    assert aligned.shape == (2, 3, 3)
    assert native.dtype == np.uint8
    assert np.any(native[:, -1] != 0)  # The last native column is outside the RGB-sized array.


def test_native_preview_converts_sdk_units_before_valid_depth_mask(depth_frame):
    rendered = depth_frame.depth_colorized(native=True)

    np.testing.assert_array_equal(rendered[0, 0], [0, 0, 0])  # A missing SDK sample.
    np.testing.assert_array_equal(rendered[0, 1], [0, 0, 0])  # 40 units means 10 mm, below range.
    np.testing.assert_array_equal(rendered[0, 2], [0, 0, 0])  # 80 units means 20 mm, at excluded boundary.
    assert np.any(rendered[0, 3] != 0)  # 160 units means 40 mm, a valid sample.


@pytest.mark.parametrize("native", [False, True])
def test_invalid_depth_is_black_and_never_contains_rgb_pixels(depth_frame, native):
    first = depth_frame.depth_colorized(native=native)
    altered_color = replace(depth_frame, color=np.zeros_like(depth_frame.color))
    second = altered_color.depth_colorized(native=native)

    np.testing.assert_array_equal(first, second)
    invalid_pixel = (0, 0) if native else (0, 2)
    np.testing.assert_array_equal(first[invalid_pixel], [0, 0, 0])


def test_absent_native_depth_cannot_be_substituted_with_aligned_depth(depth_frame):
    frame = replace(depth_frame, native_depth_raw=None)
    assert frame.depth_colorized(native=True) is None
    assert frame.depth_colorized() is not None


def test_entirely_invalid_depth_renders_black_without_warnings(depth_frame):
    frame = replace(depth_frame, depth=np.zeros_like(depth_frame.depth),
                    depth_raw=np.zeros_like(depth_frame.depth_raw),
                    native_depth_raw=np.zeros_like(depth_frame.native_depth_raw))
    assert not np.any(frame.depth_colorized())
    assert not np.any(frame.depth_colorized(native=True))


def test_field_of_view_uses_selected_sensor_factory_intrinsics(depth_frame):
    native = depth_frame.depth_fov(native=True)
    aligned = depth_frame.depth_fov()

    assert native["horizontal_deg"] == pytest.approx(90.0)
    assert native["vertical_deg"] == pytest.approx(53.1301023542)
    assert aligned["horizontal_deg"] == pytest.approx(53.1301023542)
    assert aligned["vertical_deg"] == pytest.approx(53.1301023542)


def test_field_of_view_accounts_for_off_center_principal_point(depth_frame):
    intrinsics = dict(depth_frame.native_depth_intrinsics, ppx=0.5)
    frame = replace(depth_frame, native_depth_intrinsics=intrinsics)

    expected = np.rad2deg(np.arctan(1.0 / 2.0) + np.arctan(3.0 / 2.0))
    assert frame.depth_fov(native=True)["horizontal_deg"] == pytest.approx(expected)


@pytest.mark.parametrize("intrinsics", [None, {}, {"width": 4, "height": 2, "fx": 0, "fy": 2,
                                                  "ppx": 2, "ppy": 1}])
def test_unavailable_or_invalid_intrinsics_cannot_claim_a_field_of_view(depth_frame, intrinsics):
    frame = replace(depth_frame, native_depth_intrinsics=intrinsics)
    assert frame.depth_fov(native=True) is None


class _PairedSource:
    def __init__(self, frame):
        self.frame = frame
        self.capture_count = 0
        self.error = None
        self.device_info = {"serial": "PREVIEW-TEST"}

    def capture(self):
        self.capture_count += 1
        if self.error:
            raise RuntimeError(self.error)
        return self.frame


@pytest.fixture
def preview_service(monkeypatch, tmp_path, depth_frame):
    from pybravo import vision_service as service
    from pybravo.vision.config import CameraConfig

    source = _PairedSource(depth_frame)
    config = CameraConfig("back", "realsense", roles=["depth"])
    encoded = []
    overlays = []

    def encode(image, quality=85):
        encoded.append(image.copy())
        return f"jpeg-{len(encoded)}".encode()

    def overlay(image, calibration):
        overlays.append(image.shape)
        result = image.copy()
        result[0, 0] = [41, 42, 43]
        return result

    # Real requests receive a new adapter around the same hub source each time.
    monkeypatch.setattr(service, "_get_camera", lambda: service._HubDepthCamera(source, config))
    monkeypatch.setattr(service, "_preview_cache", {})
    monkeypatch.setattr(service, "_CALIBRATION_PATH", tmp_path / "calibration.yaml")
    monkeypatch.setattr(service, "load_calibration", lambda: None)
    monkeypatch.setattr(service, "_encode_jpeg", encode)
    monkeypatch.setattr(service, "draw_roi_overlays", overlay)
    return service, source, encoded, overlays


def test_preview_viewers_share_one_render_but_recheck_live_source_each_time(preview_service):
    service, source, encoded, _ = preview_service
    first = service._preview_payload()
    second = service._preview_payload(force=True)

    assert source.capture_count == 2
    assert len(encoded) == 3  # RGB, aligned depth and native depth, once each.
    assert first == second
    assert first["captured_at"] == source.frame.timestamp
    assert first["native_depth_jpeg"] is not None


def test_native_preview_never_draws_rgb_geometry_over_full_sensor_raster(preview_service):
    service, _, encoded, overlays = preview_service
    service._preview_payload()

    assert overlays == [(2, 3, 3), (2, 3, 3)]
    native = next(image for image in encoded if image.shape == (2, 4, 3))
    np.testing.assert_array_equal(native[0, 0], [0, 0, 0])
    assert not np.any(np.all(native == [41, 42, 43], axis=2))


def test_new_snapshot_is_atomic_and_cannot_mutate_an_existing_viewer_payload(preview_service):
    service, source, encoded, _ = preview_service
    first = service._preview_payload()
    first_values = dict(first)
    source.frame = replace(source.frame, timestamp=source.frame.timestamp + 1 / 30)
    second = service._preview_payload()

    assert len(encoded) == 6
    assert first == first_values
    assert second["captured_at"] == source.frame.timestamp
    assert second["frame_number"] > first["frame_number"]
    assert second["rgb_jpeg"] != first["rgb_jpeg"]


def test_disconnected_source_cannot_be_hidden_by_shared_preview_cache(preview_service):
    service, source, encoded, _ = preview_service
    service._preview_payload()
    source.error = "camera disconnected"

    with pytest.raises(RuntimeError, match="camera disconnected"):
        service._preview_payload()
    assert len(encoded) == 3


def test_concurrent_viewers_encode_one_shared_snapshot(preview_service):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    service, source, encoded, _ = preview_service
    ready = Barrier(4)

    def view():
        ready.wait(timeout=5)
        return service._preview_payload()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(view) for _ in range(4)]
        snapshots = [future.result(timeout=5) for future in futures]

    assert source.capture_count == 4
    assert len(encoded) == 3
    assert all(snapshot == snapshots[0] for snapshot in snapshots)


async def test_stream_suppresses_duplicate_frames_with_bounded_fallback_polling(monkeypatch):
    from types import SimpleNamespace

    from pybravo import vision_service as service

    first = {"captured_at": 1000.0, "frame_number": 7, "native_depth_jpeg": b"native-first"}
    second = {"captured_at": 1000.0 + 1 / 30, "frame_number": 8, "native_depth_jpeg": b"native-second"}
    frames = iter([first, first, second, {"native_depth_jpeg": None}])
    clock = SimpleNamespace(now=0.0, sleeps=[])

    async def run_on_worker(function, *args, **kwargs):
        result = function(*args, **kwargs)
        clock.now += 0.005  # Account for work; pacing must not add a full extra frame interval.
        return result

    async def sleep(delay):
        clock.sleeps.append(delay)
        clock.now += delay

    monkeypatch.setattr(service, "_preview_payload", lambda *a, **kw: next(frames))
    monkeypatch.setattr(service, "asyncio", SimpleNamespace(to_thread=run_on_worker, sleep=sleep))
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.now))

    parts = [part async for part in service._mjpeg_stream("native_depth")]

    assert len(parts) == 2
    assert b"native-first" in parts[0]
    assert b"native-second" in parts[1]
    assert b"X-Frame-Number: 7\r\n" in parts[0]
    assert b"X-Frame-Number: 8\r\n" in parts[1]
    assert b"X-Capture-Timestamp:" in parts[0]
    assert len(clock.sleeps) == 3
    assert all(0 < delay <= 1 / 30 - 0.005 for delay in clock.sleeps)


def test_camera_replacement_invalidates_cache_even_when_frame_timestamps_match(preview_service, monkeypatch):
    from pybravo.vision.config import CameraConfig

    service, source, encoded, _ = preview_service
    original = service._preview_payload()
    replacement = _PairedSource(replace(source.frame, color=np.zeros_like(source.frame.color)))
    config = CameraConfig("back", "realsense", roles=["depth"])
    monkeypatch.setattr(service, "_get_camera", lambda: service._HubDepthCamera(replacement, config))

    changed = service._preview_payload()

    assert replacement.capture_count == 1
    assert len(encoded) == 6
    assert changed["rgb_jpeg"] != original["rgb_jpeg"]


def test_changed_calibration_invalidates_overlays_without_new_camera_frame(preview_service):
    import os

    service, _, encoded, _ = preview_service
    path = service._CALIBRATION_PATH
    path.write_text("first calibration")
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    original = service._preview_payload()
    path.write_text("updated calibration")
    os.utime(path, ns=(2_000_000_000, 2_000_000_000))

    changed = service._preview_payload()

    assert len(encoded) == 6
    assert changed["captured_at"] == original["captured_at"]
    assert changed["rgb_jpeg"] != original["rgb_jpeg"]


@pytest.mark.parametrize("camera_phase_s", [0.0, 0.011, 0.031])
async def test_stream_keeps_up_with_30hz_capture_despite_scheduler_wakeup_jitter(monkeypatch, camera_phase_s):
    from types import SimpleNamespace

    from pybravo import vision_service as service

    duration_s = 3.1
    clock = SimpleNamespace(now=0.0, reads=0, sleeps=[], wakes=0)
    wake_jitter = (0.001, 0.004, 0.006, 0.002)
    render_cost = (0.002, 0.004, 0.001, 0.003)

    def latest_capture(*args, **kwargs):
        clock.reads += 1
        assert clock.reads <= 400, "Preview scheduler is polling without a bounded wait"
        if clock.now >= duration_s:
            return {"native_depth_jpeg": None}
        # A camera runs on its own fixed 30 Hz clock; a late poll only sees
        # the newest frame and cannot recover those it has already missed.
        frame_number = int((clock.now + camera_phase_s) * 30)
        return {"captured_at": 1000 + frame_number / 30,
                "frame_number": frame_number, "native_depth_jpeg": b"depth"}

    async def run_on_worker(function, *args, **kwargs):
        result = function(*args, **kwargs)
        clock.now += render_cost[(clock.reads - 1) % len(render_cost)]
        return result

    async def sleep(delay):
        assert delay >= 0
        clock.sleeps.append(delay)
        clock.now += delay + wake_jitter[clock.wakes % len(wake_jitter)]
        clock.wakes += 1

    monkeypatch.setattr(service, "_preview_payload", latest_capture)
    monkeypatch.setattr(service, "asyncio", SimpleNamespace(to_thread=run_on_worker, sleep=sleep))
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.now))
    delivered = []
    async for part in service._mjpeg_stream("native_depth"):
        number_line = next(line for line in part.split(b"\r\n") if line.startswith(b"X-Frame-Number:"))
        delivered.append((int(number_line.split(b":", 1)[1]), clock.now))

    numbers = [number for number, _ in delivered]
    observed_fps = (len(delivered) - 1) / (delivered[-1][1] - delivered[0][1])
    assert len(numbers) == len(set(numbers)), "Duplicate captures must never count as new frames"
    assert observed_fps >= 29.0
    assert len(delivered) >= 90
    assert clock.reads <= 4 * len(delivered)
    assert sum(clock.sleeps) > duration_s / 2, "Achieve throughput by scheduling, not by busy polling"


async def test_hub_stream_waits_for_new_frame_notifications_and_advances_past_duplicate_capture(monkeypatch):
    from types import SimpleNamespace

    from pybravo import vision_service as service

    clock = SimpleNamespace(now=0.0, sleeps=[])
    waits = []
    notices = iter([SimpleNamespace(seq=11), SimpleNamespace(seq=12), None])

    class Ring:
        def nearest(self, stamp):
            return SimpleNamespace(seq=10 if stamp == 1000.0 else 12)

        def wait_newer(self, after_seq, timeout_s):
            waits.append((after_seq, timeout_s))
            notice = next(notices)
            clock.now += 1 / 30 if notice is not None else timeout_s
            return notice

    owner = SimpleNamespace(ring=Ring())
    first = {"_source": owner, "captured_at": 1000.0, "frame_number": 10, "native_depth_jpeg": b"first"}
    second = {"_source": owner, "captured_at": 1000.0 + 2 / 30,
              "frame_number": 12, "native_depth_jpeg": b"second"}
    captures = iter([first, first, second, RuntimeError("camera disconnected")])

    def preview(*args, **kwargs):
        item = next(captures)
        if isinstance(item, Exception):
            raise item
        return item

    async def run_on_worker(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def sleep(delay):
        clock.sleeps.append(delay)
        clock.now += delay

    monkeypatch.setattr(service, "_preview_payload", preview)
    monkeypatch.setattr(service, "asyncio", SimpleNamespace(to_thread=run_on_worker, sleep=sleep))
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.now))

    parts = [part async for part in service._mjpeg_stream("native_depth")]

    assert len(parts) == 2
    assert b"first" in parts[0] and b"second" in parts[1]
    assert [after for after, _ in waits] == [10, 11, 12]
    assert all(0 < timeout <= 0.5 for _, timeout in waits)
    assert not any(delay > 0 for delay in clock.sleeps), "The camera notification supplies pacing"


async def test_replacement_camera_frame_is_emitted_even_if_its_timestamp_matches(monkeypatch):
    from types import SimpleNamespace

    from pybravo import vision_service as service

    old_source, new_source = object(), object()
    frames = iter([
        {"_source": old_source, "captured_at": 1000.0, "frame_number": 1, "native_depth_jpeg": b"old-camera"},
        {"_source": new_source, "captured_at": 1000.0, "frame_number": 2, "native_depth_jpeg": b"new-camera"},
        {"native_depth_jpeg": None},
    ])
    clock = SimpleNamespace(now=0.0)

    async def run_on_worker(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def sleep(delay):
        clock.now += delay

    monkeypatch.setattr(service, "_preview_payload", lambda *a, **kw: next(frames))
    monkeypatch.setattr(service, "asyncio", SimpleNamespace(to_thread=run_on_worker, sleep=sleep))
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.now))

    parts = [part async for part in service._mjpeg_stream("native_depth")]

    assert len(parts) == 2
    assert b"old-camera" in parts[0]
    assert b"new-camera" in parts[1]
