"""Test live depth identity, transport adaptation, and local process lifecycle."""

import hashlib
import json
import struct
from collections import deque
from types import SimpleNamespace

import numpy as np
import pytest

from experimental.femto_macos import live_converter as live
from experimental.femto_macos.acquisition_decode import TRANSPORT_BYTES
from experimental.femto_macos.depth_modes import get_mode


def capture(directory, payloads):
    directory.mkdir()
    frames = []
    for index, payload in enumerate(payloads):
        name = f"frame{index}.bin"
        (directory / name).write_bytes(payload)
        frames.append({"file": name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                       "metadata_bytes": 0, "metadata_file": None, "metadata_sha256": None})
    manifest = {"schema_version": 1, "data_kind": "RAW_NOT_DEPTH", "capture_kind": "opaque_nvram_transport",
                "complete": True, "requested_frames": len(frames), "received_frames": len(frames),
                "device": {"serial": "SYNTHETIC-BOLT", "vendor_id": 0x2BC5, "product_id": 0x066B},
                "frames": frames}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def nvram_payload(blob=b"FAKE"):
    return struct.pack("<QHQHHI", 1, 0, 100, 1024, 512, len(blob)) + blob


def raw_payload(*, adc=1649, laser_millic=31500, mode="nfov"):
    selected = get_mode(mode)
    header = bytearray(160)
    struct.pack_into("<HH", header, 0, 0x5931, 2)
    struct.pack_into("<HHHH", header, 8, 42, 0, selected.width, selected.height)
    struct.pack_into("<H", header, 22, 11)
    struct.pack_into("<H", header, 56, adc)
    struct.pack_into("<H", header, 96, selected.engine_mode)
    struct.pack_into("<H", header, 98, (8 << 6) | (2 << 12))
    struct.pack_into("<H", header, 106, 19800)
    struct.pack_into("<i", header, 128, laser_millic)
    payload = bytearray(selected.transport_bytes)
    payload[:320:2] = header
    return bytes(payload)


@pytest.fixture
def nvram(tmp_path):
    return capture(tmp_path / "nvram", [nvram_payload(), nvram_payload()])


def test_verified_same_unit_calibration_returns_exact_blob_and_provenance(nvram):
    blob, evidence = live.load_unit_calibration(nvram, "SYNTHETIC-BOLT")
    assert blob == b"FAKE"
    assert evidence == {
        "serial": "SYNTHETIC-BOLT", "calibration_sha256": hashlib.sha256(b"FAKE").hexdigest(),
        "calibration_manifest_sha256": hashlib.sha256((nvram / "manifest.json").read_bytes()).hexdigest(),
    }


@pytest.mark.parametrize("serial", ["ANOTHER-BOLT", "", "  ", None])
def test_calibration_requires_selected_camera_identity(nvram, serial):
    with pytest.raises(ValueError):
        live.load_unit_calibration(nvram, serial)


@pytest.mark.parametrize("changes", [{"product_id": 123}, {"vendor_id": 456}])
def test_matching_serial_from_non_bolt_device_is_refused(nvram, changes):
    path = nvram / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["device"].update(changes)
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Femto Bolt"):
        live.load_unit_calibration(nvram, "SYNTHETIC-BOLT")


def test_corrupted_calibration_cannot_reach_live_engine(nvram):
    (nvram / "frame0.bin").write_bytes(nvram_payload(b"FAIL"))
    with pytest.raises(ValueError, match="verified"):
        live.load_unit_calibration(nvram, "SYNTHETIC-BOLT")


def test_individually_verified_but_different_calibration_reads_are_refused(tmp_path):
    directory = capture(tmp_path / "nvram", [nvram_payload(), nvram_payload(b"DIFF")])
    with pytest.raises(ValueError, match="disagree"):
        live.load_unit_calibration(directory, "SYNTHETIC-BOLT")


def test_live_transport_adapter_preserves_observation_mask_and_temperatures():
    prepared, sensor, laser, mask = live.prepare_live_frame(raw_payload())
    assert len(prepared) == live.RAW_BYTES
    assert mask.shape == (576, 640)
    assert mask.dtype == bool
    assert int(mask.sum()) == 640 * 576 - 160
    assert mask[-1, -160:].sum() == 0
    assert laser == 31.5
    assert sensor == pytest.approx(29.99082374572754)


@pytest.mark.parametrize("kwargs", [{"adc": 0x1000 | 1649}, {"adc": 0}, {"laser_millic": -50001},
                                    {"laser_millic": 150001}])
def test_invalid_temperature_metadata_is_rejected_before_processing(kwargs):
    with pytest.raises(ValueError, match="temperature"):
        live.prepare_live_frame(raw_payload(**kwargs))


@pytest.mark.parametrize("payload", [b"", b"short", bytes(TRANSPORT_BYTES - 1), bytes(TRANSPORT_BYTES + 1)],
                         ids=["empty", "short", "truncated", "oversized"])
def test_invalid_transport_length_is_rejected(payload):
    with pytest.raises(ValueError):
        live.prepare_live_frame(payload)


class FakeStream:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.writes = []
        self.stderr = deque(maxlen=16)
        self.closed = False

    def read(self, size, deadline):
        value = self.responses.popleft()
        if isinstance(value, Exception):
            raise value
        assert len(value) == size
        return value

    def read_into(self, target, deadline):
        target.cast("B")[:] = self.read(target.nbytes, deadline)

    def send(self, data, deadline):
        self.writes.append(bytes(data))

    def close(self):
        self.closed = True


@pytest.fixture
def converter(tmp_path, monkeypatch, request):
    instance = live.LiveDepthConverter(tmp_path, "SYNTHETIC-BOLT", tmp_path, tmp_path,
                                       mode=getattr(request, "param", "nfov"), compression="none")
    instance._stream = FakeStream()
    instance._container = "a" * 64
    instance._client = object()
    calls = []
    monkeypatch.setattr(live, "remove_container", lambda client, identity: calls.append(identity))
    return instance, instance._stream, calls


def reply(sequence=7, **changes):
    values = {"magic": b"FDO1", "size": live.OUTPUT_BYTES, "sequence": sequence, "width": 640,
              "height": 576, "code": 0, "milliseconds": 12.5}
    values.update(changes)
    return live.RESPONSE.pack(*values.values())


def feed_response(instance, *parts, sequence=7):
    instance._stream.responses.extend([
        live.ACK.pack(b"FDA1", 1, sequence, instance.mode.raw_bytes),
        live.ACK.pack(b"FDA1", 2, sequence, instance.mode.raw_bytes), *parts,
    ])


@pytest.mark.parametrize("converter", ["nfov", "wfov-binned"], indirect=True)
def test_conversion_correlates_acks_masks_copied_tail_and_preserves_amplitude(converter):
    instance, stream, calls = converter
    mode = instance.mode
    planes = np.empty((2, mode.height, mode.width), dtype="<u2")
    planes[0], planes[1] = 850, 101
    planes[0, 0, 0] = 0
    feed_response(instance, reply(size=mode.output_bytes, width=mode.width, height=mode.height), planes.tobytes())
    source = raw_payload(mode=mode.name)
    result = instance.convert(source, 7)
    assert result["sequence"] == 7
    assert result["process_ms"] == 12.5
    assert result["depth_mm"][0, 1] == 850
    assert result["depth_mm"][0, 0] == 0
    assert not result["depth_mm"][-1, -160:].any()
    assert int(result["valid"].sum()) == mode.width * mode.height - 161
    assert np.all(result["amplitude"] == 101)
    request = live.REQUEST.unpack(stream.writes[0])
    assert request[:4] == (b"FDI2", mode.raw_bytes, mode.raw_bytes, 7)
    assert request[-1] == 0
    assert b"".join(stream.writes[1:]) == live.prepare_live_frame(source, mode.name)[0]
    assert calls == [] and instance._stream is stream
    assert all(value >= 0 for value in result["timings_ms"].values())


@pytest.mark.parametrize("changes", [
    {"magic": b"FAKE"}, {"sequence": 8}, {"size": live.OUTPUT_BYTES + 2}, {"size": 0},
    {"width": 320}, {"height": 288}, {"code": 206}, {"milliseconds": float("nan")},
    {"milliseconds": float("inf")}, {"milliseconds": -1},
])
def test_malformed_response_closes_stream_and_own_container(converter, changes):
    instance, stream, calls = converter
    feed_response(instance, reply(**changes))
    with pytest.raises(RuntimeError, match="Invalid live depth response"):
        instance.convert(raw_payload(), 7)
    assert instance._stream is None and stream.closed
    assert calls == ["a" * 64]
    with pytest.raises(RuntimeError, match="not running"):
        instance.convert(raw_payload(), 8)


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize("field,value", [(0, b"BAD!"), (1, 3), (2, 8), (3, 10)])
def test_wrong_input_acknowledgment_fails_before_using_another_frame(converter, stage, field, value):
    instance, stream, calls = converter
    if stage == 2:
        stream.responses.append(live.ACK.pack(b"FDA1", 1, 7, live.RAW_BYTES))
    values = [b"FDA1", stage, 7, live.RAW_BYTES]
    values[field] = value
    stream.responses.append(live.ACK.pack(*values))
    with pytest.raises(RuntimeError, match="acknowledgment"):
        instance.convert(raw_payload(), 7)
    assert stream.closed and calls == ["a" * 64]


@pytest.mark.parametrize("failure", [TimeoutError("no response"), EOFError("truncated output")])
def test_partial_frame_failure_discards_converter_and_keeps_stage_evidence(converter, failure):
    instance, stream, calls = converter
    stream.stderr.append(b"frame=7 input_received")
    instance._stderr = stream.stderr
    feed_response(instance, reply(), failure)
    expected = TimeoutError if isinstance(failure, TimeoutError) else RuntimeError
    with pytest.raises(expected, match="output payload.*frame=7 input_received"):
        instance.convert(raw_payload(), 7)
    assert stream.closed and calls == ["a" * 64]


def test_timeout_diagnostics_are_bounded_and_decode_arbitrary_stderr(converter):
    instance, stream, _ = converter
    instance._stderr.append(b"x" * 2500 + b"\xfflatest stage")
    stream.responses.append(TimeoutError("no response"))
    with pytest.raises(TimeoutError) as error:
        instance.convert(raw_payload(), 7)
    assert str(error.value).endswith("\ufffdlatest stage")
    assert "header acknowledgment" in str(error.value)
    assert len(str(error.value)) < 2200


def test_bad_acquisition_is_rejected_without_discarding_healthy_engine(converter):
    instance, stream, calls = converter
    with pytest.raises(live.FrameRejectedError):
        instance.convert(b"malformed acquisition", 7)
    assert instance._stream is stream and not stream.closed
    assert stream.writes == [] and calls == []


@pytest.mark.parametrize("sequence", [-1, 2**64, True, 1.5, "7"])
def test_invalid_sequence_never_writes(converter, sequence):
    instance, stream, _ = converter
    with pytest.raises(ValueError, match="unsigned 64-bit"):
        instance.convert(raw_payload(), sequence)
    assert stream.writes == []


@pytest.mark.parametrize("field,value", [("frame_timeout_s", 0), ("frame_timeout_s", -1), ("frame_timeout_s", 61),
                                        ("startup_timeout_s", 0), ("startup_timeout_s", 121),
                                        ("startup_timeout_s", float("nan")), ("frame_timeout_s", float("inf"))])
def test_operation_deadlines_are_bounded(tmp_path, field, value):
    with pytest.raises(ValueError, match="timeout"):
        live.LiveDepthConverter(tmp_path, "BOLT", tmp_path, tmp_path, **{field: value})


@pytest.mark.parametrize("threads", [True, False, 0, -1, 9, 1.5, 4.0, "4", None])
def test_invalid_live_thread_count_is_rejected_before_docker_access(tmp_path, monkeypatch, threads):
    monkeypatch.setattr(live, "DockerUnixClient", lambda *args: pytest.fail("Docker must not be contacted"))

    with pytest.raises(ValueError, match="threads must be an integer from 1 to 8"):
        live.LiveDepthConverter(tmp_path, "BOLT", tmp_path, tmp_path, worker_threads=threads)


@pytest.fixture
def local_runtime(nvram, tmp_path, monkeypatch, request):
    options = getattr(request, "param", "nfov")
    options = {"mode": options} if isinstance(options, str) else options
    mode = options.get("mode", "nfov")
    selected = get_mode(mode)
    instance = live.LiveDepthConverter(nvram, "SYNTHETIC-BOLT", tmp_path / "sdk", tmp_path / "work", **options)
    state = {"calls": [], "architecture": "aarch64", "failure": None,
             "ready": live.READY.pack(b"FDY3", 3, 2, 2, 0, selected.engine_mode, selected.width,
                                      selected.height, selected.output_bytes, 0)}
    monkeypatch.setenv("DOCKER_HOST", "unix:///synthetic/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    class Client:
        def __init__(self, endpoint, events):
            self.events = events
            state["endpoint"] = endpoint

        def json(self, method, path, deadline):
            state["calls"].append((method, path))
            live.remaining(deadline, self.events)
            if path == "/info":
                return {"OSType": "linux", "Architecture": state["architecture"]}
            return {"Id": "sha256:" + "b" * 64}

        def put_files(self, container, files, deadline):
            state["files"] = files
            if state["failure"] == "upload":
                raise RuntimeError("injected setup failure")

        def exec(self, container, command, deadline):
            state["command"] = command
            if state["failure"] == "exec":
                raise RuntimeError("injected setup failure")
            state["stream"] = FakeStream(state["ready"])
            return state["stream"]

    def runtime(*args):
        state["calls"].append(("cache",))
        if state["failure"] == "cache":
            raise RuntimeError("injected setup failure")
        return SimpleNamespace(worker=b"WORKER", engine=b"ENGINE", image_id="sha256:" + "b" * 64,
                               identity="c" * 64, cache_hit=True,
                               manifest={"engine_sha256": "d" * 64, "worker_sha256": "e" * 64})

    def create(*args, **kwargs):
        state["create_options"] = kwargs
        return "a" * 64

    monkeypatch.setattr(live, "DockerUnixClient", Client)
    monkeypatch.setattr(live, "ensure_runtime", runtime)
    monkeypatch.setattr(live, "create_container", create)
    monkeypatch.setattr(live, "remove_container", lambda *args: state["calls"].append(("remove", args[1])))
    yield instance, state
    instance.close()


def test_live_default_forwards_eight_worker_threads_and_records_provenance(local_runtime):
    instance, state = local_runtime

    instance.start()

    assert state["create_options"] == {"purpose": "live", "worker_threads": 8}
    assert instance.provenance["worker_threads"] == 8


@pytest.mark.parametrize(("local_runtime", "expected_threads"), [({"worker_threads": 1}, 1),
                                                               ({"worker_threads": 4}, 4),
                                                               ({"worker_threads": 8}, 8)],
                         indirect=["local_runtime"])
def test_explicit_live_worker_threads_reach_container_and_provenance(local_runtime, expected_threads):
    instance, state = local_runtime

    instance.start()

    assert state["create_options"] == {"purpose": "live", "worker_threads": expected_threads}
    assert instance.provenance["worker_threads"] == expected_threads


@pytest.mark.parametrize("local_runtime", ["nfov", "wfov-binned"], indirect=True)
def test_start_uses_pinned_cached_runtime_and_only_uploads_runtime_plus_unit_calibration(local_runtime):
    instance, state = local_runtime
    instance.start()
    assert state["endpoint"] == "unix:///synthetic/docker.sock"
    assert state["files"] == {"stream_depth_engine": (b"WORKER", 0o500),
                              "libdepthengine.so.2.0": (b"ENGINE", 0o400), "calibration.bin": (b"FAKE", 0o400)}
    assert state["command"][-1] == instance.mode.name
    assert instance.provenance["engine_version"] == [2, 2, 0]
    assert instance.provenance["runtime_cache_hit"] is True
    assert instance.provenance["depth_mode"] == instance.mode.name
    assert instance.provenance["factory_calibration_used"] is True
    with pytest.raises(RuntimeError, match="already started"):
        instance.start()
    instance.close()
    instance.close()
    assert state["calls"].count(("remove", "a" * 64)) == 1


@pytest.mark.parametrize("endpoint", ["tcp://remote:2375", "ssh://someone@remote", "unix:///safe\nunsafe"])
def test_remote_docker_is_rejected_before_runtime_or_private_data(local_runtime, monkeypatch, endpoint):
    instance, state = local_runtime
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    with pytest.raises(ValueError, match="local"):
        instance.start()
    assert state["calls"] == []
    assert "files" not in state


def test_wrong_architecture_is_rejected_before_runtime_or_private_data(local_runtime):
    instance, state = local_runtime
    state["architecture"] = "amd64"
    with pytest.raises(ValueError, match="ARM64"):
        instance.start()
    assert state["calls"] == [("GET", "/info")]
    assert "files" not in state


@pytest.mark.parametrize("failure", ["cache", "upload", "exec"])
def test_setup_failure_removes_only_container_created_by_this_start(local_runtime, failure):
    instance, state = local_runtime
    state["failure"] = failure
    with pytest.raises(RuntimeError, match="injected setup failure"):
        instance.start()
    assert instance._container is None and instance._stream is None
    assert (("remove", "a" * 64) in state["calls"]) == (failure != "cache")


@pytest.mark.parametrize("index,value", [(0, b"FAKE"), (1, 2), (2, 3), (5, 7), (6, 320), (7, 288), (8, 1), (9, 2)])
def test_handshake_requires_protocol_engine_geometry_and_known_capabilities(local_runtime, index, value):
    instance, state = local_runtime
    ready = list(live.READY.unpack(state["ready"]))
    ready[index] = value
    state["ready"] = live.READY.pack(*ready)
    with pytest.raises(RuntimeError, match="handshake"):
        instance.start()
    assert state["stream"].closed
    assert state["calls"][-1] == ("remove", "a" * 64)


def test_cancellation_before_start_never_contacts_docker(nvram, tmp_path, monkeypatch):
    import threading
    event = threading.Event()
    event.set()
    instance = live.LiveDepthConverter(nvram, "SYNTHETIC-BOLT", tmp_path, tmp_path, cancel_event=event)
    monkeypatch.setattr(live, "DockerUnixClient", lambda *args: pytest.fail("Docker must not be contacted"))
    with pytest.raises(live.OperationCancelled):
        instance.start()


def test_lossless_compression_reconstructs_every_original_uint16_sample(tmp_path):
    block = pytest.importorskip("lz4.block")
    mode = get_mode("wfov-binned")
    source = bytearray(raw_payload(mode=mode.name))
    samples = np.frombuffer(source, dtype="<u2", offset=320, count=(mode.raw_bytes - 320) // 2)
    samples[:] = np.arange(len(samples), dtype=np.uint16) % 2000
    samples[0] = 0xFFFF
    parts, *_ = live._frame_parts(bytes(source), mode)
    instance = live.LiveDepthConverter(tmp_path, "BOLT", tmp_path, tmp_path, mode=mode.name)
    instance._lz4 = block
    instance._shuffle = np.empty((2, mode.raw_bytes // 2), dtype=np.uint8)
    encoding, encoded = instance._encode(parts)
    assert encoding == 1
    decoded = block.decompress(encoded[0], uncompressed_size=mode.raw_bytes)
    reconstructed = np.frombuffer(decoded, dtype=np.uint8).reshape(2, -1).T.copy().tobytes()
    assert reconstructed == b"".join(parts)


def test_incompressible_input_falls_back_to_unmodified_views(tmp_path):
    block = pytest.importorskip("lz4.block")
    mode = get_mode("wfov-binned")
    source = np.random.default_rng(10).integers(0, 256, mode.raw_bytes, dtype=np.uint8).tobytes()
    parts = (memoryview(source),)
    instance = live.LiveDepthConverter(tmp_path, "BOLT", tmp_path, tmp_path, mode=mode.name)
    instance._lz4 = block
    instance._shuffle = np.empty((2, mode.raw_bytes // 2), dtype=np.uint8)
    encoding, encoded = instance._encode(parts)
    assert encoding == 0 and encoded is parts


def test_wide_adapter_preserves_full_uint16_codes_and_masks_only_copied_tail():
    mode = get_mode("wfov-binned")
    payload = bytearray(raw_payload(mode=mode.name))
    struct.pack_into("<H", payload, 320, 0xFFFF)
    copied = np.arange(160, dtype="<u2").tobytes()
    copied_from = mode.raw_bytes - mode.height * 2
    payload[copied_from:copied_from + 320] = copied
    payload[mode.raw_bytes + 320:] = b"\xff" * (mode.transport_bytes - mode.raw_bytes - 320)

    prepared, sensor, laser, mask = live.prepare_live_frame(bytes(payload), mode=mode.name)

    assert len(prepared) == 4718592
    assert struct.unpack_from("<H", prepared)[0] == 0xFFFF
    assert prepared[-320:] == copied
    assert mask.shape == (512, 512)
    assert int(mask.sum()) == 512 * 512 - 160
    assert mask[-1, :-160].all()
    assert not mask[-1, -160:].any()
    assert laser == 31.5
    assert sensor == pytest.approx(29.99082374572754)


def test_wide_header_does_not_assume_narrow_empirical_output_format():
    payload = bytearray(raw_payload(mode="wfov-binned"))
    header = bytearray(payload[:320:2])
    struct.pack_into("<H", header, 22, 12)
    payload[:320:2] = header
    prepared, _, _, mask = live.prepare_live_frame(bytes(payload), mode="wfov-binned")
    assert len(prepared) == 4718592
    assert mask.shape == (512, 512)


@pytest.mark.parametrize(("offset", "value"), [(0, 0), (2, 1), (12, 640), (14, 576), (96, 4),
                                                (98, (7 << 6) | (2 << 12)),
                                                (98, 1 | (8 << 6) | (2 << 12))])
def test_malformed_wide_acquisition_header_is_rejected(offset, value):
    payload = bytearray(raw_payload(mode="wfov-binned"))
    header = bytearray(payload[:320:2])
    struct.pack_into("<H", header, offset, value)
    payload[:320:2] = header
    with pytest.raises(ValueError):
        live.prepare_live_frame(bytes(payload), mode="wfov-binned")


def test_wide_stride_padding_must_be_zero():
    payload = bytearray(raw_payload(mode="wfov-binned"))
    payload[1] = 1
    with pytest.raises(ValueError):
        live.prepare_live_frame(bytes(payload), mode="wfov-binned")


@pytest.mark.parametrize("size_change", [-1, 1])
def test_wide_transport_requires_exact_bounded_size(size_change):
    payload = raw_payload(mode="wfov-binned")
    damaged = payload[:-1] if size_change == -1 else payload + b"\0"
    with pytest.raises(ValueError, match="exact"):
        live.prepare_live_frame(damaged, mode="wfov-binned")


@pytest.mark.parametrize(("source", "selected"), [("nfov", "wfov-binned"), ("wfov-binned", "nfov")])
def test_transport_cannot_select_its_own_mode(source, selected):
    with pytest.raises(ValueError):
        live.prepare_live_frame(raw_payload(mode=source), mode=selected)
