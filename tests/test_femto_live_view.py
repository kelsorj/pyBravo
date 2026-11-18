"""Hardware-free preview tests: camera identity, honest RGB, framing and age."""

import base64
import io
import json
from collections import deque
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from experimental.femto_macos import live_converter
from experimental.femto_macos import live_view as live


def packet(*, kind=2, sequence=1, mono=100_000_000_000, wall=1_000_000_000_000, **changes):
    values = dict(kind=kind, payload=bytes([255, 0, 0]) * 48, width=8, height=6, sdk_format=22,
                  sequence=sequence, host_monotonic_ns=mono, host_wall_ns=wall, sdk_timestamp_raw=42)
    values.update(changes)
    return live.Packet(**values)


def wire(**changes):
    values = dict(magic=b"FBLIVE01", kind=2, length=3, width=8, height=6, fmt=22,
                  flags=0, sequence=1, mono=100_000_000_000, wall=1_000_000_000_000, sdk=42)
    values.update(changes)
    return live.HEADER.pack(*values.values())


class FragmentedStream(io.BytesIO):
    def read(self, count=-1):
        return super().read(min(count, 3))


def test_packet_reader_reassembles_fragmented_header_and_payload():
    result = live.read_packet(FragmentedStream(wire() + b"rgb"))
    assert result == packet(payload=b"rgb")


def test_clean_stream_eof_is_distinct_from_truncated_frame():
    assert live.read_packet(io.BytesIO()) is None
    with pytest.raises(ValueError, match="Truncated"):
        live.read_packet(io.BytesIO(b"FBLIVE01"))
    with pytest.raises(ValueError, match="Truncated"):
        live.read_packet(io.BytesIO(wire() + b"rg"))


@pytest.mark.parametrize("changes", [
    {"magic": b"FAKE0000"}, {"kind": 3}, {"flags": 1}, {"length": 0},
    {"length": live.MAX_PAYLOAD + 1}, {"kind": 0, "length": 65537},
    {"width": 0}, {"height": 0}, {"width": 4097}, {"height": 3073},
    {"width": 4096, "height": 3072}, {"mono": 0}, {"wall": 0}, {"sequence": 0},
    {"kind": 1}, {"kind": 1, "width": 7680, "height": 434, "fmt": 8, "length": 7680 * 434 * 2 - 1},
])
def test_invalid_camera_header_rejected_before_reading_body(changes):
    stream = io.BytesIO(wire(**changes) + b"untrusted body")
    with pytest.raises(ValueError):
        live.read_packet(stream)
    assert stream.tell() == live.HEADER.size


def test_raw_transport_has_exact_dimensions_format_and_bytes():
    body = bytes(7680 * 434 * 2)
    frame = live.read_packet(io.BytesIO(wire(kind=1, width=7680, height=434, fmt=8, length=len(body)) + body))
    assert (frame.kind, frame.width, frame.height, frame.sdk_format) == (1, 7680, 434, 8)
    assert frame.payload == body


def test_hello_can_precede_frame_counters_and_timestamps():
    frame = live.read_packet(io.BytesIO(wire(kind=0, length=2, width=0, height=0, fmt=0,
                                           sequence=0, mono=0, wall=0) + b"{}"))
    assert frame.kind == 0
    assert frame.payload == b"{}"


@pytest.mark.parametrize(("fmt", "pixel"), [(22, b"\xff\x00\x00"), (23, b"\x00\x00\xff")])
def test_rgb_and_bgr_transports_produce_true_red_color_not_ir(fmt, pixel):
    jpeg = live.decode_color(packet(sdk_format=fmt, payload=pixel * 48))
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (6, 8, 3)
    assert np.all(image[:, :, 2] >= 250)
    assert np.all(image[:, :, :2] <= 5)


def test_yuyv_color_transport_decodes_correctly():
    jpeg = live.decode_color(packet(sdk_format=0, payload=bytes([235, 128]) * 48))
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (6, 8, 3)
    assert np.all(image >= 250)


def test_mjpeg_must_match_declared_dimensions():
    jpeg = live.decode_color(packet())
    assert live.decode_color(packet(sdk_format=5, payload=jpeg)) == jpeg
    with pytest.raises(ValueError, match="dimensions"):
        live.decode_color(packet(sdk_format=5, payload=jpeg, width=16))


@pytest.mark.parametrize("changes", [
    {"kind": 1}, {"sdk_format": 8}, {"width": 4097}, {"height": 0},
    {"sdk_format": 0, "width": 7}, {"sdk_format": 0, "payload": b"short"},
    {"sdk_format": 22, "payload": b"short"}, {"sdk_format": 23, "payload": b"short"},
    {"sdk_format": 5, "payload": b"not a JPEG"},
])
def test_invalid_or_infrared_frames_cannot_be_labeled_rgb(changes):
    with pytest.raises(ValueError):
        live.decode_color(packet(**changes))


@pytest.fixture
def state(monkeypatch):
    clock = {"mono": 100.0, "wall": 1000.0}
    monkeypatch.setattr(live.time, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(live.time, "time", lambda: clock["wall"])
    instance = live.PreviewState("SYNTHETIC-BOLT")
    instance.accept_hello({"serial": "SYNTHETIC-BOLT", "color": {"interface": 0}})
    instance.converter_ready = True
    return instance, clock


def add_pair(instance, *, depth_sequence=1, color_sequence=1, wall=1_000_000_000_000):
    instance.accept_color(packet(sequence=color_sequence, wall=wall))
    instance.accept_depth(packet(kind=1, sequence=depth_sequence, wall=wall),
                          np.full((576, 640), 500, np.uint16), 10.0)


@pytest.mark.parametrize("hello", [{"serial": "ANOTHER-BOLT"}, {}, [], None])
def test_mismatched_identity_never_opens_preview(hello):
    instance = live.PreviewState("SYNTHETIC-BOLT")
    with pytest.raises(ValueError, match="identities"):
        instance.accept_hello(hello)
    assert instance.snapshot()["live"] is False
    assert instance.snapshot()["connected"] is False


def test_frames_require_camera_identity_first():
    instance = live.PreviewState("SYNTHETIC-BOLT")
    with pytest.raises(ValueError, match="identity"):
        instance.accept_color(packet())
    with pytest.raises(ValueError, match="identity"):
        instance.accept_depth(packet(kind=1), np.zeros((576, 640), np.uint16), 10)


def test_nearest_rgb_is_paired_to_depth_instead_of_newest_rgb(state):
    instance, _ = state
    instance.accept_color(packet(sequence=1, mono=100_000_000_000))
    instance.accept_color(packet(sequence=2, mono=100_080_000_000))
    instance.accept_color(packet(sequence=3, mono=100_200_000_000))
    instance.accept_depth(packet(kind=1, mono=100_100_000_000), np.full((576, 640), 500, np.uint16), 10)
    result = instance.snapshot()
    assert result["live"] is True
    assert result["color_sequence"] == 2
    assert result["pair_delta_ms"] == 20
    assert result["color_registered_to_depth"] is False
    assert result["hardware_sync_verified"] is False
    assert result["rgb_jpeg"] and result["depth_jpeg"]


@pytest.mark.parametrize(("delta_ns", "expected_live"), [(100_000_000, True), (100_000_001, False)])
def test_pairing_tolerance_is_enforced_at_boundary(state, delta_ns, expected_live):
    instance, _ = state
    instance.accept_color(packet(mono=100_000_000_000 + delta_ns))
    instance.accept_depth(packet(kind=1), np.full((576, 640), 500, np.uint16), 10)
    result = instance.snapshot()
    assert result["live"] is expected_live
    assert (result["rgb_jpeg"] is not None) is expected_live


def test_single_rgb_view_does_not_claim_live_depth(state):
    instance, _ = state
    instance.accept_color(packet())
    result = instance.snapshot()
    assert result["live"] is False
    assert result["rgb_jpeg"] is not None
    assert result["depth_jpeg"] is None


@pytest.mark.parametrize("clock_type", ["mono", "wall"])
def test_frames_become_stale_even_if_only_one_clock_advances(state, clock_type):
    instance, clock = state
    add_pair(instance)
    assert instance.snapshot()["live"] is True
    clock[clock_type] += 2
    result = instance.snapshot()
    assert result["live"] is False
    assert result["depth_fps"] == 0
    with pytest.raises(ValueError, match="no longer current"):
        instance.point(1, 1, 1)


@pytest.mark.parametrize("wall", [997_000_000_000, 1_002_000_000_000])
def test_old_or_future_capture_time_cannot_look_live_when_just_received(state, wall):
    instance, _ = state
    add_pair(instance, wall=wall)
    assert instance.snapshot()["live"] is False


def test_disconnect_keeps_last_view_but_marks_it_unavailable_for_live_measurement(state):
    instance, _ = state
    add_pair(instance)
    instance.disconnected("USB disconnected")
    result = instance.snapshot()
    assert result["live"] is False
    assert result["connected"] is False
    assert result["error"] == "USB disconnected"
    assert result["depth_jpeg"] is not None
    with pytest.raises(ValueError, match="no longer current"):
        instance.point(1, 1, 1)


def test_reconnect_discards_previous_camera_frames_and_allows_reset_counters(state):
    instance, _ = state
    add_pair(instance, depth_sequence=4, color_sequence=5)
    instance.disconnected("USB disconnected")
    generation = instance.generation
    instance.accept_hello({"serial": "SYNTHETIC-BOLT"})
    reset = instance.snapshot()
    assert reset["generation"] > generation
    assert reset["depth_sequence"] is None
    assert reset["color_sequence"] is None
    assert reset["depth_jpeg"] is None
    assert reset["rgb_jpeg"] is None
    add_pair(instance)
    assert instance.snapshot()["live"] is True


def test_converter_failure_immediately_removes_live_status(state):
    instance, _ = state
    add_pair(instance)
    instance.converter_error = "engine stopped"
    result = instance.snapshot()
    assert result["live"] is False
    assert result["converter_error"] == "engine stopped"
    with pytest.raises(ValueError, match="no longer current"):
        instance.point(1, 1, 1)


def test_future_timestamp_cannot_be_used_for_live_measurement(state):
    instance, _ = state
    add_pair(instance, wall=1_002_000_000_000)
    with pytest.raises(ValueError, match="no longer current"):
        instance.point(1, 1, 1)


@pytest.mark.parametrize("sequence", [1, 0])
def test_duplicate_or_backward_camera_sequences_are_refused(state, sequence):
    instance, _ = state
    add_pair(instance)
    with pytest.raises(ValueError, match="sequence did not advance"):
        instance.accept_color(packet(sequence=sequence))
    with pytest.raises(ValueError, match="sequence did not advance"):
        instance.accept_depth(packet(kind=1, sequence=sequence), np.zeros((576, 640), np.uint16), 10)


@pytest.mark.parametrize(("shape", "dtype", "milliseconds"), [
    ((480, 640), np.uint16, 10), ((576, 640), np.float32, 10), ((576, 640), np.uint16, -1),
    ((576, 640), np.uint16, float("nan")), ((576, 640), np.uint16, float("inf")),
])
def test_invalid_depth_output_does_not_enter_preview(state, shape, dtype, milliseconds):
    instance, _ = state
    with pytest.raises(ValueError):
        instance.accept_depth(packet(kind=1), np.zeros(shape, dtype), milliseconds)
    assert instance.snapshot()["depth_jpeg"] is None


def test_depth_measurement_uses_requested_frame_and_reports_zero_as_invalid(state):
    instance, _ = state
    first = np.full((576, 640), 400, np.uint16)
    first[2, 3] = 0
    instance.accept_depth(packet(kind=1), first, 10)
    first[:] = 999  # The display owns a copy, not the producer's reusable buffer.
    instance.accept_depth(packet(kind=1, sequence=2), np.full((576, 640), 500, np.uint16), 10)
    assert instance.point(1, 1, 1).items() >= {"x": 1, "y": 1, "sequence": 1, "z_mm": 400, "valid": True}.items()
    assert instance.point(3, 2, 1).items() >= {"x": 3, "y": 2, "sequence": 1, "z_mm": None, "valid": False}.items()
    assert instance.point(1, 1, 2)["z_mm"] == 500


@pytest.mark.parametrize(("x", "y", "sequence"), [(-1, 1, 1), (640, 1, 1), (1, -1, 1), (1, 576, 1), (1, 1, 999)])
def test_invalid_or_unknown_measurement_pixel_is_refused(state, x, y, sequence):
    instance, _ = state
    add_pair(instance)
    with pytest.raises(ValueError):
        instance.point(x, y, sequence)


def test_history_and_color_buffers_remain_bounded(state):
    instance, _ = state
    for sequence in range(1, 31):
        add_pair(instance, depth_sequence=sequence, color_sequence=sequence)
    assert len(instance.colors) == 24
    assert len(instance.depth_history) == 8
    assert instance.snapshot()["depth_sequence"] == 30
    with pytest.raises(ValueError, match="no longer current"):
        instance.point(0, 0, 22)
    assert instance.point(0, 0, 23)["z_mm"] == 500


def test_no_data_depth_pixels_render_black_and_image_cache_honors_range(state):
    instance, _ = state
    instance.accept_depth(packet(kind=1), np.zeros((576, 640), np.uint16), 10)
    result = instance.snapshot()
    image = cv2.imdecode(np.frombuffer(base64.b64decode(result["depth_jpeg"]), np.uint8), cv2.IMREAD_COLOR)
    assert np.count_nonzero(image) == 0
    assert result["valid_depth_fraction"] == 0
    assert instance.snapshot(include_images=False)["depth_jpeg"] is None
    instance.accept_depth(packet(kind=1, sequence=2), np.full((576, 640), 500, np.uint16), 10)
    assert instance.snapshot(800)["depth_jpeg"] != instance.snapshot(2000)["depth_jpeg"]


def test_depth_from_previous_connection_is_discarded_after_reconnect(tmp_path, monkeypatch):
    preview = live.LivePreview("SYNTHETIC-BOLT", tmp_path, tmp_path, tmp_path, tmp_path / "capture.sock")
    preview.state.accept_hello({"serial": "SYNTHETIC-BOLT"})
    preview.pending = (packet(kind=1), preview.state.generation)
    calls = []

    class Converter:
        def __init__(self, *args, **kwargs):
            assert kwargs == {'mode': 'nfov', 'cancel_event': preview.stop}

        def start(self):
            calls.append("start")

        def convert(self, payload, sequence):
            preview.state.disconnected("reconnect during conversion")
            preview.state.accept_hello({"serial": "SYNTHETIC-BOLT"})
            preview.stop.set()
            return {"depth_mm": np.full((576, 640), 500, np.uint16),
                    "valid": np.ones((576, 640), bool), "process_ms": 10}

        def close(self):
            calls.append("close")

    monkeypatch.setattr(live_converter, "LiveDepthConverter", Converter)
    preview._convert()
    assert calls == ["start", "close"]
    assert preview.state.snapshot()["depth_sequence"] is None


def test_ingest_drops_queued_raw_frames_and_clears_pending_on_disconnect(tmp_path):
    preview = live.LivePreview("SYNTHETIC-BOLT", tmp_path, tmp_path, tmp_path, tmp_path / "capture.sock")
    hello = json.dumps({"serial": "SYNTHETIC-BOLT"}).encode()
    raw = bytes(7680 * 434 * 2)
    header = dict(kind=1, width=7680, height=434, fmt=8, length=len(raw))
    stream = io.BytesIO(wire(kind=0, length=len(hello)) + hello
                        + wire(sequence=1, **header) + raw
                        + wire(sequence=2, **header) + raw
                        + wire(sequence=3, **header) + raw)

    class Client:
        def settimeout(self, timeout):
            pass

        def makefile(self, mode):
            assert mode == "rb"
            return stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class Listener:
        calls = 0

        def accept(self):
            self.calls += 1
            if self.calls == 1:
                return Client(), None
            raise OSError("listener closed")

    preview.listener = Listener()
    preview._ingest()
    assert preview.state.dropped_depth == 2
    assert preview.pending is None
    assert preview.state.connected is False
    assert preview.state.snapshot()["error"] == "Capture helper disconnected"


@pytest.mark.parametrize('intentional_stop', [False, True])
def test_empty_capture_identity_stream_distinguishes_failure_from_requested_stop(tmp_path, caplog, intentional_stop):
    preview = live.LivePreview('SYNTHETIC-BOLT', tmp_path, tmp_path, tmp_path, tmp_path / 'capture.sock')
    preview.pending = (packet(kind=1), 0)
    class Client:
        def settimeout(self, timeout):
            pass
        def makefile(self, mode):
            if intentional_stop:
                preview.stop.set()
            return io.BytesIO(b'')
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    class Listener:
        calls = 0
        def accept(self):
            self.calls += 1
            if self.calls == 1:
                return Client(), None
            raise OSError('listener closed')
    preview.listener = Listener()
    original_error = preview.state.error

    preview._ingest()

    assert preview.pending is None
    assert preview.client is None
    if intentional_stop:
        assert preview.state.error == original_error
        assert 'Live camera input ended' not in caplog.text
    else:
        assert preview.state.error == 'Capture helper ended before sending camera identity'
        assert 'Capture helper ended before sending camera identity' in caplog.text


def test_web_routes_report_state_measurements_and_lifecycle_without_hardware(state):
    instance, _ = state
    add_pair(instance)
    calls = []
    preview = SimpleNamespace(state=instance, start=lambda: calls.append("start"), close=lambda: calls.append("close"))
    with TestClient(live.create_app(preview)) as client:
        assert client.get("/").status_code == 200
        status = client.get("/status").json()
        assert status["live"] is True
        assert status["rgb_jpeg"] is None
        assert client.get("/point?x=2&y=3&sequence=1").json()["z_mm"] == 500
        assert client.get("/point?x=640&y=3&sequence=1").status_code == 409
        assert client.get("/point?x=2&y=3&sequence=99").status_code == 409
        with client.websocket_connect("/frames?max_mm=800") as websocket:
            frame = websocket.receive_json()
            assert frame["live"] is True
            assert frame["rgb_jpeg"] and frame["depth_jpeg"]
    assert calls == ["start", "close"]


@pytest.fixture
def recovery(state, tmp_path, monkeypatch):
    instance, _ = state
    add_pair(instance)
    preview = live.LivePreview("SYNTHETIC-BOLT", tmp_path, tmp_path, tmp_path / "work", tmp_path / "capture.sock")
    preview.state = instance
    preview.pending = (packet(kind=1, sequence=2, payload=b"raw-2"), instance.generation)
    script = SimpleNamespace(actions=deque(), calls=[], starts=[], conversions=[], waits=[],
                             instances=[], options=[], fail_start=None, fail_starts=set(), fail_close=False,
                             cancel_start=None, stop_after_waits=None, stop_during_backoff=False)

    def wait(seconds):
        script.waits.append(seconds)
        return script.stop_during_backoff or script.stop_after_waits == len(script.waits)

    class Converter:
        def __init__(self, *args, **kwargs):
            self.number = len(script.instances) + 1
            script.instances.append(self)
            script.options.append(kwargs)

        def start(self):
            script.calls.append(("start", self.number))
            script.starts.append(instance.snapshot(include_images=False))
            if script.cancel_start == self.number:
                preview.stop.set()
                raise RuntimeError("startup cancelled")
            if script.fail_start == self.number or self.number in script.fail_starts:
                raise RuntimeError("replacement engine failed to initialize")

        def convert(self, payload, sequence):
            script.calls.append(("convert", self.number, sequence))
            script.conversions.append(instance.snapshot(include_images=False))
            action = script.actions.popleft()
            if script.actions:
                next_packet = packet(kind=1, sequence=sequence + 1, payload=f"raw-{sequence + 1}".encode())
                preview.pending = (next_packet, instance.generation)
            else:
                preview.stop.set()
            if isinstance(action, Exception):
                raise action
            return action() if callable(action) else action

        def close(self):
            script.calls.append(("close", self.number))
            if script.fail_close:
                raise RuntimeError("cleanup unavailable")

    monkeypatch.setattr(preview.stop, "wait", wait)
    monkeypatch.setattr(live_converter, "LiveDepthConverter", Converter)
    return preview, script


def converted_depth():
    return {"depth_mm": np.full((576, 640), 600, np.uint16), "valid": np.ones((576, 640), bool), "process_ms": 12}


def test_failed_conversion_restarts_and_only_successful_current_frame_clears_error(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError("reply timeout"), converted_depth()])

    preview._convert()

    assert len(script.instances) == 2
    assert script.waits == [1]
    assert script.starts[1]["converter_error"] == "reply timeout"
    assert script.starts[1]["converter_ready"] is False
    assert script.starts[1]["live"] is False
    assert script.conversions[1]["converter_ready"] is True
    assert script.conversions[1]["converter_error"] == "reply timeout"
    assert script.conversions[1]["live"] is False
    final = preview.state.snapshot(include_images=False)
    assert final["converter_error"] is None
    assert final["depth_sequence"] == 3
    assert final["live"] is True
    assert preview.state.point(0, 0, 3)["z_mm"] == 600
    assert script.calls == [("start", 1), ("convert", 1, 2), ("close", 1),
                            ("start", 2), ("convert", 2, 3), ("close", 2)]


def test_failed_frame_retains_raw_color_and_identity_evidence_locally(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError("reply timeout"), converted_depth()])
    preview._convert()
    assert (preview.work / "conversion_failure_1.bin").read_bytes() == b"raw-2"
    evidence = json.loads((preview.work / "conversion_failure_1.json").read_text())
    assert evidence["sequence"] == 2
    assert evidence["error"] == "reply timeout"
    assert evidence["profiles"]["serial"] == "SYNTHETIC-BOLT"
    saved_color = cv2.imread(str(preview.work / "conversion_failure_1.jpg"))
    assert saved_color.shape == (6, 8, 3)
    assert len(list(preview.work.glob("conversion_failure_*"))) == 3


def test_more_than_three_spaced_conversion_failures_still_recover(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError("first"), converted_depth(), TimeoutError("second"),
                           converted_depth(), TimeoutError("third"), converted_depth(),
                           TimeoutError("fourth"), converted_depth()])
    preview._convert()
    assert len(script.instances) == 5
    assert script.waits == [1, 2, 4, 8]
    final = preview.state.snapshot(include_images=False)
    assert final["converter_ready"] is True
    assert final["live"] is True
    assert final["converter_error"] is None
    assert final["depth_sequence"] == 9
    assert final["converter_restarts"] == 4
    assert len(list(preview.work.glob("conversion_failure_*.bin"))) == 3
    assert (preview.work / "conversion_failure_3.bin").read_bytes() == b"raw-6"
    assert (preview.work / "conversion_failure_1.bin").read_bytes() == b"raw-8"
    assert json.loads((preview.work / "conversion_failure_1.json").read_text())["failure_count"] == 4


def test_replacement_initialization_failure_retries_until_success(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError("first"), converted_depth()])
    script.fail_start = 2
    preview._convert()
    assert len(script.instances) == 3
    assert len(script.conversions) == 2
    assert script.calls[-1] == ("close", 3)
    assert script.waits == [1, 2]
    assert preview.state.converter_error is None
    assert preview.state.converter_ready is True
    assert preview.state.snapshot()["live"] is True


def test_startup_failure_backoff_is_bounded_and_cancellable(recovery):
    preview, script = recovery
    script.fail_starts = set(range(1, 10))
    script.stop_after_waits = 8
    preview._convert()
    assert script.waits == [1, 2, 4, 8, 16, 30, 30, 30]
    assert len(script.instances) == 8
    assert script.conversions == []
    assert preview.state.converter_ready is False
    assert preview.state.converter_restarts == 8
    assert all(options == {'mode': 'nfov', 'cancel_event': preview.stop} for options in script.options)


def test_successful_run_resets_recovery_backoff_after_thirty_frames(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError('first'), *[converted_depth() for _ in range(30)],
                           TimeoutError('after healthy run'), converted_depth()])
    preview._convert()
    assert script.waits == [1, 1]
    assert preview.state.converter_error is None
    assert preview.state.converter_restarts == 2


def test_malformed_frame_is_dropped_without_restarting_healthy_converter(recovery):
    preview, script = recovery
    script.actions.extend([live_converter.FrameRejectedError('bad sensor header'), converted_depth()])
    preview._convert()
    assert len(script.instances) == 1
    assert script.waits == []
    assert script.calls == [('start', 1), ('convert', 1, 2), ('convert', 1, 3), ('close', 1)]
    assert preview.state.rejected_depth == 1
    assert preview.state.last_rejected_reason == 'bad sensor header'
    assert preview.state.converter_restarts == 0
    assert preview.state.converter_error is None
    assert not list(preview.work.glob('conversion_failure_*'))


def test_shutdown_during_startup_closes_partial_converter_without_retry(recovery):
    preview, script = recovery
    script.cancel_start = 1
    preview._convert()
    assert script.options[0]['cancel_event'] is preview.stop
    assert script.calls == [('start', 1), ('close', 1)]
    assert script.waits == []
    assert preview.state.converter_restarts == 0


def test_failed_diagnostic_write_does_not_disable_conversion_recovery(recovery, monkeypatch):
    preview, script = recovery
    script.actions.extend([TimeoutError('input timeout'), converted_depth()])
    def failed_write(*args):
        raise OSError('disk full')
    monkeypatch.setattr(type(preview.work), 'write_bytes', failed_write)
    preview._convert()
    assert script.waits == [1]
    assert preview.state.converter_error is None
    assert preview.state.snapshot()['depth_sequence'] == 3


def test_converter_cleanup_failure_does_not_disable_retry_or_shutdown(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError('input timeout'), converted_depth()])
    script.fail_close = True
    preview._convert()
    assert script.waits == [1]
    assert len(script.instances) == 2
    assert preview.state.converter_error is None


def test_shutdown_during_backoff_prevents_new_engine_creation(recovery):
    preview, script = recovery
    script.actions.extend([TimeoutError("first"), converted_depth()])
    script.stop_during_backoff = True
    preview._convert()
    assert len(script.instances) == 1
    assert script.waits == [1]
    assert preview.state.converter_error == "first"
    assert preview.state.converter_ready is False


def test_success_from_old_connection_does_not_clear_recovery_error(recovery):
    preview, script = recovery

    def reconnect_before_result():
        preview.state.disconnected("camera restarted")
        preview.state.accept_hello({"serial": "SYNTHETIC-BOLT"})
        return converted_depth()

    script.actions.extend([TimeoutError("first"), reconnect_before_result])
    preview._convert()
    final = preview.state.snapshot(include_images=False)
    assert final["converter_error"] == "first"
    assert final["depth_sequence"] is None
    assert final["live"] is False


@pytest.fixture
def wide_state(state):
    instance = live.PreviewState("SYNTHETIC-BOLT", mode="wfov-binned")
    instance.accept_hello({"serial": "SYNTHETIC-BOLT", "depth_mode": "wfov-binned",
                           "depth_profile": {"width": 8192, "height": 290, "sdk_format": 8}})
    instance.converter_ready = True
    return instance


def test_wide_wire_reader_accepts_exact_transport_without_confusing_depth_dimensions():
    body = bytes(8192 * 290 * 2)
    frame = live.read_packet(io.BytesIO(wire(kind=1, width=8192, height=290, fmt=8, length=len(body)) + body),
                             mode="wfov-binned")
    assert (frame.width, frame.height, frame.sdk_format) == (8192, 290, 8)
    assert frame.payload == body


@pytest.mark.parametrize(("mode", "width", "height", "length"), [
    ("nfov", 8192, 290, 8192 * 290 * 2), ("wfov-binned", 7680, 434, 7680 * 434 * 2),
    ("wfov-binned", 512, 512, 512 * 512 * 2), ("wfov-binned", 8192, 290, 8192 * 290 * 2 - 1),
])
def test_wire_reader_rejects_other_mode_or_depth_image_size_before_body(mode, width, height, length):
    stream = io.BytesIO(wire(kind=1, width=width, height=height, fmt=8, length=length))
    with pytest.raises(ValueError, match="transport"):
        live.read_packet(stream, mode=mode)
    assert stream.tell() == live.HEADER.size


@pytest.mark.parametrize("hello", [
    {"serial": "SYNTHETIC-BOLT"},
    {"serial": "SYNTHETIC-BOLT", "depth_mode": "nfov"},
    {"serial": "SYNTHETIC-BOLT", "depth_mode": "wfov-binned", "depth_profile": {"width": 7680, "height": 434, "sdk_format": 8}},
    {"serial": "SYNTHETIC-BOLT", "depth_mode": "wfov-binned", "depth_profile": {"width": 8192, "height": 290, "sdk_format": 5}},
    {"serial": "SYNTHETIC-BOLT", "depth_mode": "wfov-binned", "depth_profile": []},
])
def test_wide_view_requires_explicit_matching_mode_and_profile(hello):
    instance = live.PreviewState("SYNTHETIC-BOLT", mode="wfov-binned")
    with pytest.raises(ValueError, match="mode"):
        instance.accept_hello(hello)
    assert instance.connected is False


def test_narrow_view_does_not_silently_accept_wide_capture_identity():
    instance = live.PreviewState("SYNTHETIC-BOLT")
    with pytest.raises(ValueError, match="modes disagree"):
        instance.accept_hello({"serial": "SYNTHETIC-BOLT", "depth_mode": "wfov-binned"})


def test_wide_view_uses_square_image_point_bounds_and_explicit_metadata(wide_state):
    wide_state.accept_color(packet())
    depth = np.full((512, 512), 350, np.uint16)
    depth[511, 511] = 251
    wide_state.accept_depth(packet(kind=1), depth, 12)
    result = wide_state.snapshot()
    assert result["live"] is True
    assert result["depth_mode"] == "wfov-binned"
    assert (result["depth_width"], result["depth_height"]) == (512, 512)
    assert result["depth_fov_deg"] == [120, 120]
    assert result["minimum_specified_distance_mm"] == 250
    image = cv2.imdecode(np.frombuffer(base64.b64decode(result["depth_jpeg"]), np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (512, 512, 3)
    assert wide_state.point(511, 511, 1)["z_mm"] == 251
    with pytest.raises(ValueError, match="outside"):
        wide_state.point(512, 0, 1)
    with pytest.raises(ValueError, match="outside"):
        wide_state.point(0, 512, 1)


def test_wide_view_rejects_narrow_depth_array(wide_state):
    with pytest.raises(ValueError, match="512 by 512"):
        wide_state.accept_depth(packet(kind=1), np.full((576, 640), 350, np.uint16), 12)
    assert wide_state.snapshot()["depth_sequence"] is None


def test_wide_mode_is_forwarded_to_converter_initialization_and_output(wide_state, tmp_path, monkeypatch):
    preview = live.LivePreview("SYNTHETIC-BOLT", tmp_path, tmp_path, tmp_path, tmp_path / "capture.sock", mode="wfov-binned")
    preview.state = wide_state
    preview.pending = (packet(kind=1), wide_state.generation)
    received = []

    class Converter:
        def __init__(self, *args, **kwargs):
            received.append(kwargs)

        def start(self):
            pass

        def convert(self, payload, sequence):
            preview.stop.set()
            return {"depth_mm": np.full((512, 512), 350, np.uint16), "valid": np.ones((512, 512), bool), "process_ms": 12}

        def close(self):
            pass

    monkeypatch.setattr(live_converter, "LiveDepthConverter", Converter)
    preview._convert()
    assert received == [{"mode": "wfov-binned", "cancel_event": preview.stop}]
    assert preview.state.point(511, 511, 1)["z_mm"] == 350


@pytest.mark.parametrize("limit", [-1, 33, True, 1.5, None])
def test_recording_budget_must_be_a_bounded_integer(tmp_path, limit):
    with pytest.raises(ValueError, match="between 0 and 32"):
        live.LivePreview("SYNTHETIC-BOLT", tmp_path, tmp_path, tmp_path, tmp_path / "capture.sock", record_frames=limit)


@pytest.fixture
def recording(tmp_path, monkeypatch):
    preview = live.LivePreview("SYNTHETIC-BOLT", tmp_path, tmp_path, tmp_path, tmp_path / "capture.sock",
                               mode="wfov-binned", record_frames=2)
    frames = deque([
        packet(kind=0, payload=json.dumps({"serial": "SYNTHETIC-BOLT", "depth_mode": "wfov-binned"}).encode()),
        packet(kind=1, sequence=1, width=8192, height=290, sdk_format=8, payload=b"original-raw-1"),
        packet(kind=1, sequence=2, width=8192, height=290, sdk_format=8, payload=b"original-raw-2"),
        packet(kind=1, sequence=3, width=8192, height=290, sdk_format=8, payload=b"original-raw-3"),
        None,
    ])

    class Client:
        def settimeout(self, timeout):
            pass

        def makefile(self, mode):
            return io.BytesIO()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class Listener:
        connected = False

        def accept(self):
            if self.connected:
                raise OSError("listener closed")
            self.connected = True
            return Client(), None

    def read_packet(stream, *, mode):
        assert mode == "wfov-binned"
        return frames.popleft()

    preview.listener = Listener()
    monkeypatch.setattr(live, "read_packet", read_packet)
    return preview


def test_recording_retains_only_budgeted_original_frames_and_mode_metadata(recording):
    recording._ingest()
    assert recording.recorded_frames == 2
    assert sorted(path.name for path in recording.work.glob("raw_live_*.bin")) == ["raw_live_000000.bin", "raw_live_000001.bin"]
    assert (recording.work / "raw_live_000000.bin").read_bytes() == b"original-raw-1"
    assert (recording.work / "raw_live_000001.bin").read_bytes() == b"original-raw-2"
    metadata = json.loads((recording.work / "raw_live_000001.json").read_text())
    assert metadata["mode"] == "wfov-binned"
    assert metadata["serial"] == "SYNTHETIC-BOLT"
    assert metadata["sequence"] == 2
    assert (metadata["width"], metadata["height"]) == (8192, 290)


def test_existing_recording_metadata_is_preserved_without_creating_raw_file(recording):
    metadata = recording.work / "raw_live_000000.json"
    metadata.write_text("existing evidence")
    recording._ingest()
    assert metadata.read_text() == "existing evidence"
    assert not (recording.work / "raw_live_000000.bin").exists()
    assert recording.recorded_frames == 0


def test_existing_recording_raw_file_is_preserved_and_new_metadata_is_rolled_back(recording):
    raw = recording.work / "raw_live_000000.bin"
    raw.write_bytes(b"existing original")
    recording._ingest()
    assert raw.read_bytes() == b"existing original"
    assert not (recording.work / "raw_live_000000.json").exists()
    assert recording.recorded_frames == 0
