"""Runtime cache identity, corruption recovery and owned-container cleanup."""

import hashlib
import json
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from experimental.femto_macos import runtime_cache as cache
from experimental.femto_macos.docker_transport import OperationCancelled

IMAGE_ID = "sha256:" + "a" * 64
CONTAINER_ID = "b" * 64
EXEC_ID = "c" * 64


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class CompilerStream:
    exec_id = EXEC_ID

    def __init__(self):
        self.closed = False
        self.failure = None

    def collect(self, deadline):
        if self.failure:
            raise self.failure
        return b""

    def diagnostics(self):
        return "synthetic compiler diagnostic"

    def close(self):
        self.closed = True


class BuildAPI:
    events = ()
    path = "/tmp/synthetic-docker.sock"

    def __init__(self):
        self.calls = []
        self.stream = CompilerStream()
        self.status = {"Running": False, "ExitCode": 0}
        self.worker = b"ELF-synthetic-runtime"
        self.download_failure = None
        self.start_failure = None

    def json(self, method, path, deadline, *, data=None):
        self.calls.append(("json", method, path, data))
        if path.startswith("/containers/create"):
            return {"Id": CONTAINER_ID}
        assert path == f"/exec/{EXEC_ID}/json"
        return self.status

    def request(self, method, path, deadline, **kwargs):
        self.calls.append(("request", method, path, kwargs))
        if path.endswith("/start") and self.start_failure:
            raise self.start_failure
        return 204, b""

    def put_files(self, container, files, deadline):
        assert container == CONTAINER_ID
        self.calls.append(("upload", files))

    def exec(self, container, command, deadline, *, stdin):
        assert container == CONTAINER_ID
        self.calls.append(("compile", command, stdin))
        return self.stream

    def get_file(self, container, name, deadline):
        assert (container, name) == (CONTAINER_ID, "stream_depth_engine")
        self.calls.append(("download", name))
        if self.download_failure:
            raise self.download_failure
        return self.worker


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    source_root = tmp_path / "source"
    sdk_root = tmp_path / "sdk"
    source = write(source_root / "stream_depth_engine.cpp", b"synthetic worker source")
    header = write(sdk_root / "src/device/femtobolt/rawphase/depthengine/k4aplugin.h", b"synthetic header")
    engine = write(sdk_root / "extensions/depthengine/linux_arm64/libdepthengine.so.2.0", b"synthetic engine")
    monkeypatch.setattr(cache, "HERE", source_root)
    removed = []
    monkeypatch.setattr(cache, "remove_container", lambda api, identity: removed.append(identity) or True)
    api = BuildAPI()
    return {"api": api, "sdk": sdk_root, "cache": tmp_path / "cache", "source": source,
            "header": header, "engine": engine, "removed": removed}


def ensure(runtime, *, image=IMAGE_ID, deadline=None):
    return cache.ensure_runtime(runtime["api"], image, runtime["sdk"], runtime["cache"],
                                deadline if deadline is not None else time.monotonic() + 3)


def test_cache_builds_once_and_reuses_exact_verified_binary_without_docker(runtime):
    first = ensure(runtime)
    calls = list(runtime["api"].calls)
    second = ensure(runtime)

    assert first.cache_hit is False
    assert second.cache_hit is True
    assert first.worker == second.worker == b"ELF-synthetic-runtime"
    assert first.engine == second.engine == b"synthetic engine"
    assert first.identity == second.identity
    assert runtime["api"].calls == calls
    assert runtime["api"].stream.closed is True
    assert runtime["removed"] == [CONTAINER_ID]
    assert first.manifest["worker_sha256"] == hashlib.sha256(first.worker).hexdigest()


def test_build_upload_and_cache_never_contain_device_calibration_or_engine_payload(runtime):
    bundle = ensure(runtime)
    upload = next(call[1] for call in runtime["api"].calls if call[0] == "upload")
    assert upload == {"stream_depth_engine.cpp": (b"synthetic worker source", 0o400),
                      "k4aplugin.h": (b"synthetic header", 0o400)}
    assert set(bundle.manifest) == {"schema_version", "image_id", "source_sha256", "header_sha256",
                                    "engine_sha256", "compiler_flags", "worker_sha256"}
    assert sorted(path.suffix for path in runtime["cache"].iterdir()) == [".bin", ".json", ".lock"]
    assert (runtime["cache"] / (bundle.identity + ".bin")).read_bytes() == b"ELF-synthetic-runtime"


@pytest.mark.parametrize("changed", ["source", "header", "engine", "image", "flags"])
def test_every_build_input_invalidates_cache_identity(runtime, monkeypatch, changed):
    initial = ensure(runtime)
    image = IMAGE_ID
    if changed == "image":
        image = "sha256:" + "d" * 64
    elif changed == "flags":
        monkeypatch.setattr(cache, "COMPILER_FLAGS", [*cache.COMPILER_FLAGS, "-DNEW_BUILD"])
    else:
        runtime[changed].write_bytes(b"changed input bytes")
    updated = ensure(runtime, image=image)
    assert updated.identity != initial.identity
    assert updated.cache_hit is False
    assert runtime["removed"] == [CONTAINER_ID, CONTAINER_ID]


@pytest.mark.parametrize("corruption", ["worker", "manifest", "bad_json", "symlink"])
def test_cache_corruption_is_rebuilt_without_following_symlinks(runtime, corruption, tmp_path):
    initial = ensure(runtime)
    binary = runtime["cache"] / (initial.identity + ".bin")
    manifest_path = runtime["cache"] / (initial.identity + ".json")
    outside = tmp_path / "unrelated.bin"
    outside.write_bytes(b"keep this unrelated file")
    if corruption == "worker":
        binary.write_bytes(b"tampered worker")
    elif corruption == "manifest":
        manifest = json.loads(manifest_path.read_text())
        manifest["source_sha256"] = "incorrect"
        manifest_path.write_text(json.dumps(manifest))
    elif corruption == "bad_json":
        manifest_path.write_text("{incomplete")
    else:
        binary.unlink()
        binary.symlink_to(outside)
    rebuilt = ensure(runtime)
    assert rebuilt.cache_hit is False
    assert rebuilt.identity == initial.identity
    assert binary.read_bytes() == b"ELF-synthetic-runtime"
    assert outside.read_bytes() == b"keep this unrelated file"
    assert runtime["removed"] == [CONTAINER_ID, CONTAINER_ID]


@pytest.mark.parametrize("image", ["latest", "repo:tag", "sha256:short", "sha256:" + "Z" * 64])
def test_cache_requires_pinned_image_before_build_or_lookup(runtime, image):
    with pytest.raises(ValueError, match="pinned image"):
        ensure(runtime, image=image)
    assert runtime["api"].calls == []


@pytest.mark.parametrize("failure_stage", ["compile_output", "compiler_status", "running", "download", "start"])
def test_failed_build_always_removes_owned_container_and_never_caches_success(runtime, failure_stage):
    api = runtime["api"]
    if failure_stage == "compile_output":
        api.stream.failure = EOFError("truncated compiler output")
    elif failure_stage == "compiler_status":
        api.status = {"Running": False, "ExitCode": 1}
    elif failure_stage == "running":
        api.status = {"Running": True, "ExitCode": 0}
    elif failure_stage == "download":
        api.download_failure = RuntimeError("download failed")
    else:
        api.start_failure = RuntimeError("start failed")
    with pytest.raises((RuntimeError, EOFError)):
        ensure(runtime)
    assert runtime["removed"] == [CONTAINER_ID]
    assert list(runtime["cache"].glob("*.bin")) == []
    assert list(runtime["cache"].glob("*.json")) == []
    if failure_stage != "start":
        assert api.stream.closed is True


def test_cancelled_build_is_rejected_before_files_or_docker_are_used(runtime):
    event = threading.Event()
    event.set()
    runtime["api"].events = (event,)
    with pytest.raises(OperationCancelled):
        ensure(runtime)
    assert runtime["api"].calls == []
    assert not runtime["cache"].exists()


def test_expired_startup_deadline_cannot_start_a_build(runtime):
    with pytest.raises(TimeoutError):
        ensure(runtime, deadline=time.monotonic() - 1)
    assert runtime["api"].calls == []


def test_contended_cache_lock_still_honors_cancellation(runtime, monkeypatch):
    event = threading.Event()
    runtime["api"].events = (event,)

    def busy_lock(*args):
        event.set()
        raise BlockingIOError("held by other builder")

    monkeypatch.setattr(cache.fcntl, "flock", busy_lock)
    with pytest.raises(OperationCancelled):
        ensure(runtime)
    assert runtime["api"].calls == []


def test_group_writable_cache_is_refused_before_docker(runtime):
    runtime["cache"].mkdir(mode=0o700)
    runtime["cache"].chmod(0o770)
    with pytest.raises(ValueError, match="private directory"):
        ensure(runtime)
    assert runtime["api"].calls == []


def test_cache_directory_symlink_is_refused(runtime, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    runtime["cache"].symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="private directory"):
        ensure(runtime)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("source_kind", ["empty", "symlink", "directory"])
def test_unbounded_or_nonregular_runtime_inputs_never_reach_compiler(runtime, source_kind, tmp_path):
    runtime["source"].unlink()
    if source_kind == "empty":
        runtime["source"].write_bytes(b"")
    elif source_kind == "symlink":
        runtime["source"].symlink_to(write(tmp_path / "elsewhere.cpp", b"code"))
    else:
        runtime["source"].mkdir()
    with pytest.raises((OSError, ValueError)):
        ensure(runtime)
    assert runtime["api"].calls == []


def test_created_container_is_restricted_and_addressed_only_by_returned_id():
    api = BuildAPI()
    identity = cache.create_container(api, IMAGE_ID, time.monotonic() + 1, purpose="build")
    config = api.calls[0][3]
    assert identity == CONTAINER_ID
    assert config["Image"] == IMAGE_ID
    assert config["HostConfig"]["NetworkMode"] == "none"
    assert config["HostConfig"]["CapDrop"] == ["ALL"]
    assert config["HostConfig"]["SecurityOpt"] == ["no-new-privileges"]
    assert "Binds" not in config["HostConfig"]
    assert "Privileged" not in config["HostConfig"]
    assert api.calls[1][2] == f"/containers/{CONTAINER_ID}/start"


@pytest.mark.parametrize("threads", [1, 4, 8])
def test_container_thread_setting_matches_mesa_environment_and_cpu_budget(threads):
    api = BuildAPI()

    cache.create_container(api, IMAGE_ID, time.monotonic() + 1, purpose="live", worker_threads=threads)

    config = api.calls[0][3]
    assert config["Env"] == [f"LP_NUM_THREADS={threads}"]
    assert config["HostConfig"]["NanoCpus"] == threads * 1_000_000_000
    assert config["HostConfig"]["NetworkMode"] == "none"
    assert config["HostConfig"]["CapDrop"] == ["ALL"]


@pytest.mark.parametrize("threads", [True, False, 0, -1, 9, 1.5, 4.0, "4", None])
def test_invalid_container_thread_count_is_rejected_before_docker_calls(threads):
    api = BuildAPI()

    with pytest.raises(ValueError, match="threads must be an integer from 1 to 8"):
        cache.create_container(api, IMAGE_ID, time.monotonic() + 1, purpose="live", worker_threads=threads)

    assert api.calls == []


def test_runtime_compilation_keeps_four_threads_independent_of_live_default(runtime):
    ensure(runtime)

    config = runtime["api"].calls[0][3]
    assert config["Labels"]["org.pybravo.purpose"] == "femto-build"
    assert config["Env"] == ["LP_NUM_THREADS=4"]
    assert config["HostConfig"]["NanoCpus"] == 4_000_000_000


def test_cleanup_uses_a_fresh_uncancelled_client_and_only_owned_immutable_identity(monkeypatch):
    original = BuildAPI()
    event = threading.Event()
    event.set()
    original.events = (event,)
    clients = []

    class Cleanup:
        def __init__(self, endpoint):
            self.endpoint = endpoint
            self.calls = []
            clients.append(self)

        def request(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return 204, b""

    monkeypatch.setattr(cache, "DockerUnixClient", Cleanup)
    assert cache.remove_container(original, CONTAINER_ID) is True
    assert clients[0].endpoint == "unix:///tmp/synthetic-docker.sock"
    assert clients[0].calls[0][0][:2] == ("DELETE", f"/containers/{CONTAINER_ID}?force=1")
    assert clients[0].calls[0][1] == {"allow_status": (404,)}


@pytest.mark.parametrize("identity", ["named-container", "../other", "short"])
def test_cleanup_refuses_names_and_arbitrary_resource_paths(identity):
    with pytest.raises(ValueError, match="owned container identity"):
        cache.remove_container(BuildAPI(), identity)


@pytest.mark.parametrize("error", [EOFError("closed"), TimeoutError("deadline"), OSError("socket failed")])
def test_failed_cleanup_is_reported_without_claiming_success(monkeypatch, error):
    class Cleanup:
        def __init__(self, endpoint):
            pass

        def request(self, *args, **kwargs):
            raise error

    monkeypatch.setattr(cache, "DockerUnixClient", Cleanup)
    assert cache.remove_container(BuildAPI(), CONTAINER_ID) is False


def test_linux_cache_location_respects_xdg_cache_home(monkeypatch, tmp_path):
    monkeypatch.setattr(cache.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert cache.default_cache_dir() == tmp_path / "pyBravo/femto-runtime"


@pytest.mark.parametrize("failure", [OperationCancelled("cancelled after create"),
                                    EOFError("lost create response"), TimeoutError("create response timeout")])
def test_lost_create_response_recovers_only_this_attempts_verified_container(monkeypatch, failure):
    api = BuildAPI()
    original_json = api.json
    inspected, removed = [], []

    def lost_response(method, path, deadline, *, data=None):
        original_json(method, path, deadline, data=data)
        raise failure

    class Recovery:
        def __init__(self, endpoint):
            assert endpoint == "unix:///tmp/synthetic-docker.sock"

        def request(self, method, path, deadline, **kwargs):
            if method == "DELETE":
                assert path == f"/containers/{CONTAINER_ID}?force=1"
                removed.append(CONTAINER_ID)
                return 204, b""
            creation = api.calls[0]
            name = parse_qs(urlsplit(creation[2]).query)["name"][0]
            inspected.append((method, path))
            assert path == f"/containers/{name}/json"
            return 200, json.dumps({"Id": CONTAINER_ID, "Name": "/" + name, "Image": IMAGE_ID,
                                    "Config": {"Labels": creation[3]["Labels"]}}).encode()

    api.json = lost_response
    monkeypatch.setattr(cache, "DockerUnixClient", Recovery)
    with pytest.raises(type(failure)) as caught:
        cache.create_container(api, IMAGE_ID, time.monotonic() + 1, purpose="live")
    assert caught.value is failure
    assert len(inspected) == 1
    assert removed == [CONTAINER_ID]
    labels = api.calls[0][3]["Labels"]
    assert len(labels["org.pybravo.owner"]) == 32
    assert labels["org.pybravo.purpose"] == "femto-live"


@pytest.mark.parametrize("mismatch", ["name", "image", "owner", "purpose", "identity"])
def test_creation_recovery_never_deletes_an_unrelated_container(monkeypatch, mismatch):
    api = BuildAPI()
    inspected, removed = [], []
    name, owner = "pybravo-depth-build-test", "d" * 32
    labels = {"org.pybravo.owner": owner, "org.pybravo.purpose": "femto-build"}
    information = {"Id": CONTAINER_ID, "Name": "/" + name, "Image": IMAGE_ID, "Config": {"Labels": labels}}
    if mismatch == "name":
        information["Name"] = "/unrelated"
    elif mismatch == "image":
        information["Image"] = "sha256:" + "e" * 64
    elif mismatch == "owner":
        labels["org.pybravo.owner"] = "not-ours"
    elif mismatch == "purpose":
        labels["org.pybravo.purpose"] = "unrelated"
    else:
        information["Id"] = "name-instead-of-immutable-id"

    class Recovery:
        def __init__(self, endpoint):
            pass

        def request(self, method, path, deadline, **kwargs):
            if method == "DELETE":
                removed.append(path)
                return 204, b""
            inspected.append((method, path))
            return 200, json.dumps(information).encode()

    monkeypatch.setattr(cache, "DockerUnixClient", Recovery)
    cache._recover_creation(api, name, IMAGE_ID, "build", owner)
    assert inspected == [("GET", f"/containers/{name}/json")]
    assert removed == []


def test_failed_creation_inspection_preserves_original_failure_without_deletion(monkeypatch):
    api = BuildAPI()
    original_json = api.json
    removed = []

    def lost_response(method, path, deadline, *, data=None):
        original_json(method, path, deadline, data=data)
        raise TimeoutError("original create timeout")

    class Recovery:
        def __init__(self, endpoint):
            pass

        def request(self, *args, **kwargs):
            raise EOFError("inspection also failed")

    api.json = lost_response
    monkeypatch.setattr(cache, "DockerUnixClient", Recovery)
    monkeypatch.setattr(cache, "remove_container", lambda client, identity: removed.append(identity) or True)
    with pytest.raises(TimeoutError, match="original create timeout"):
        cache.create_container(api, IMAGE_ID, time.monotonic() + 1, purpose="live")
    assert removed == []


def test_start_refuses_old_conversion_still_unwinding_without_touching_docker(tmp_path, monkeypatch):
    from experimental.femto_macos import live_converter

    converter = live_converter.LiveDepthConverter(tmp_path / "nvram", "SYNTHETIC", tmp_path / "sdk", tmp_path / "work")
    monkeypatch.setattr(live_converter, "load_unit_calibration", lambda *a: pytest.fail("startup crossed active conversion"))
    converter._lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            converter.start()
    finally:
        converter._lock.release()
    assert converter._container is None
    assert converter._stream is None
