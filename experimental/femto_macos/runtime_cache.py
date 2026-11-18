"""Content-addressed Linux worker cache, excluding all camera calibration data."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from experimental.femto_macos.docker_transport import DockerUnixClient, remaining

logger = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
COMPILER_FLAGS = ["-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror"]


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def default_cache_dir() -> Path:
    base = Path.home() / "Library/Caches" if sys.platform == "darwin" else Path(
        os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "pyBravo/femto-runtime"


def _read_regular(path: Path, limit: int) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError(f"Invalid bounded runtime file: {path}")
        data = source.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError(f"Runtime file changed during its read: {path}")
        return data


def create_container(api: DockerUnixClient, image_id: str, deadline: float, *, purpose: str,
                     worker_threads: int = 4) -> str:
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("Runtime containers require a pinned image identity")
    if type(worker_threads) is not int or not 1 <= worker_threads <= 8:
        raise ValueError("Depth worker threads must be an integer from 1 to 8")
    owner = uuid.uuid4().hex
    name = "pybravo-depth-" + purpose + "-" + owner[:12]
    config = {
        "Image": image_id, "Cmd": ["sleep", "infinity"],
        "Env": [f"LP_NUM_THREADS={worker_threads}"],
        "Labels": {"org.pybravo.purpose": "femto-" + purpose, "org.pybravo.owner": owner},
        "HostConfig": {"NetworkMode": "none", "CapDrop": ["ALL"],
                       "SecurityOpt": ["no-new-privileges"], "NanoCpus": worker_threads * 1_000_000_000,
                       "Memory": 2 * 1024**3, "PidsLimit": 64},
    }
    try:
        created = api.json("POST", "/containers/create?name=" + name, deadline, data=config)
        identity = created.get("Id")
        if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise RuntimeError("Docker returned an invalid container identity")
    except Exception:
        _recover_creation(api, name, image_id, purpose, owner)
        raise
    try:
        api.request("POST", f"/containers/{identity}/start", deadline)
    except Exception:
        remove_container(api, identity)
        raise
    return identity


def _recover_creation(api: DockerUnixClient, name: str, image_id: str, purpose: str, owner: str) -> None:
    """Find only our own creation if its response was lost before returning an ID."""
    cleanup = DockerUnixClient("unix://" + api.path)
    deadline = time.monotonic() + 5
    reconcile_until = time.monotonic() + 1
    try:
        while True:
            status, payload = cleanup.request("GET", f"/containers/{quote(name, safe='')}/json", deadline,
                                              allow_status=(404,))
            if status != 404:
                break
            if time.monotonic() >= reconcile_until:
                return
            time.sleep(.05)
        info = json.loads(payload)
        labels = info.get("Config", {}).get("Labels", {})
        identity = info.get("Id")
        if (not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity)
                or info.get("Name") != "/" + name or info.get("Image") != image_id
                or labels.get("org.pybravo.owner") != owner
                or labels.get("org.pybravo.purpose") != "femto-" + purpose):
            logger.error("Refusing to remove an unverified Docker creation named %s", name)
            return
        cleanup.request("DELETE", f"/containers/{identity}?force=1", deadline, allow_status=(404,))
    except (OSError, RuntimeError, TimeoutError, EOFError, ValueError, AttributeError):
        logger.warning("Could not resolve interrupted owned Docker creation %s", name, exc_info=True)


def remove_container(api: DockerUnixClient, identity: str) -> bool:
    """Delete only the immutable ID returned for this worker's own container."""
    if not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("Invalid owned container identity")
    # Cleanup remains possible when the caller's operation was cancelled.
    cleanup = DockerUnixClient("unix://" + api.path)
    try:
        cleanup.request("DELETE", f"/containers/{identity}?force=1", time.monotonic() + 5,
                        allow_status=(404,))
        return True
    except (OSError, RuntimeError, TimeoutError, EOFError):
        logger.warning("Could not remove owned Femto container %s", identity, exc_info=True)
        return False


@dataclass(frozen=True)
class RuntimeBundle:
    worker: bytes
    engine: bytes
    identity: str
    image_id: str
    manifest: dict
    cache_hit: bool


def _atomic_write(path: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def ensure_runtime(api: DockerUnixClient, image_id: str, sdk_dir: Path, cache_dir: Path,
                   deadline: float) -> RuntimeBundle:
    """Compile once per exact source/header/engine/base-image combination.

    No NVRAM, raw frames or serial numbers are accepted by this cache builder.
    The builder container is removed before returning, including on failure.
    """
    remaining(deadline, api.events)
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("Runtime cache requires a pinned image identity")
    source = _read_regular(HERE / "stream_depth_engine.cpp", 128 * 1024)
    header = _read_regular(sdk_dir / "src/device/femtobolt/rawphase/depthengine/k4aplugin.h", 512 * 1024)
    engine = _read_regular(sdk_dir / "extensions/depthengine/linux_arm64/libdepthengine.so.2.0", 8 * 1024 * 1024)
    expected = {"schema_version": 1, "image_id": image_id, "source_sha256": sha256(source),
                "header_sha256": sha256(header), "engine_sha256": sha256(engine), "compiler_flags": COMPILER_FLAGS}
    identity = sha256(json.dumps(expected, sort_keys=True, separators=(",", ":")).encode())
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = cache_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("Runtime cache must be a private directory owned by this user")
    descriptor = os.open(cache_dir / (identity + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            remaining(deadline, api.events)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(.05, remaining(deadline, api.events)))
        manifest_path, worker_path = cache_dir / (identity + ".json"), cache_dir / (identity + ".bin")
        try:
            manifest = json.loads(_read_regular(manifest_path, 16 * 1024))
            worker = _read_regular(worker_path, 8 * 1024 * 1024)
            if any(manifest.get(key) != value for key, value in expected.items()) or manifest.get("worker_sha256") != sha256(worker):
                raise ValueError("Cached runtime hashes do not match")
            return RuntimeBundle(worker, engine, identity, image_id, manifest, True)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError):
            logger.warning("Discarding invalid Femto runtime cache entry %s", identity)
        container = create_container(api, image_id, deadline, purpose="build")
        try:
            api.put_files(container, {"stream_depth_engine.cpp": (source, 0o400), "k4aplugin.h": (header, 0o400)}, deadline)
            stream = api.exec(container, ["g++", *COMPILER_FLAGS, "-I/work", "/work/stream_depth_engine.cpp",
                                          "-ldl", "-o", "/work/stream_depth_engine"], deadline, stdin=False)
            try:
                stream.collect(deadline)
                status = api.json("GET", f"/exec/{quote(stream.exec_id, safe='')}/json", deadline)
                if status.get("Running") or status.get("ExitCode") != 0:
                    raise RuntimeError("Depth worker compilation failed: " + stream.diagnostics())
            finally:
                stream.close()
            worker = api.get_file(container, "stream_depth_engine", deadline)
            manifest = {**expected, "worker_sha256": sha256(worker)}
            _atomic_write(worker_path, worker)
            _atomic_write(manifest_path, (json.dumps(manifest, sort_keys=True) + "\n").encode())
            return RuntimeBundle(worker, engine, identity, image_id, manifest, False)
        finally:
            remove_container(api, container)
    finally:
        os.close(descriptor)
