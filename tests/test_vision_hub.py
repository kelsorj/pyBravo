"""The camera list, the hub that runs it, and the hub's routes."""

import asyncio
import time

import pytest
import yaml
from fastapi import HTTPException

from pybravo.profile.profile import BravoProfile
from pybravo.vision import hub_api
from pybravo.vision.config import (
    CameraConfig,
    camera_config_from_dict,
    cameras_file,
    load_camera_configs,
    save_camera_configs,
)
from pybravo.vision.frames import unpack_frame_message
from pybravo.vision.hub import CameraHub
from pybravo.vision.mjpeg import MjpegReader
from pybravo.vision.sources.base import CameraError, CameraSource
from tests.fakes.fake_camera_device import frame_jpeg


class StubSource(CameraSource):
    """A camera that publishes only when the test tells it to."""

    kind = "stub"

    def __init__(self, config):
        super().__init__(config.id, name=config.name, roles=config.roles)
        self.config = config
        self.stopped = False
        self.controls = []

    def start(self):
        if self.config.options.get("broken"):
            raise RuntimeError("no such device")

    def stop(self, timeout_s: float = 3.0):
        self.stopped = True

    def push(self, count=1, at=None):
        for _ in range(count):
            self._publish(frame_jpeg(self._seq + 1), captured_at=at)

    def still(self, framesize=None, **_):
        if framesize == "bogus":
            raise CameraError("unknown framesize")
        return self._make_frame(frame_jpeg(900))

    def control(self, var, val):
        self.controls.append((var, val))
        return {var: val}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("PYBRAVO_CAMERAS_FILE", str(tmp_path / "cameras.local.yaml"))
    hub = CameraHub(
        # Real kinds, so the list can be saved and read back; the factory
        # below builds a stub for every one of them.
        [CameraConfig("side", "synthetic", name="Side", roles=["head_side"]),
         CameraConfig("top", "synthetic", roles=["deck_overview"]),
         CameraConfig("off", "synthetic", enabled=False),
         CameraConfig("bad", "synthetic", options={"broken": True})],
        factory=StubSource,
    )
    hub.start()
    hub_api.set_hub(hub)
    yield hub
    hub.stop()
    hub_api.set_hub(None)


# -- camera list -----------------------------------------------------------


def test_camera_entry_is_validated_and_keeps_its_options():
    config = camera_config_from_dict({"id": "side", "kind": "mjpeg_http", "name": "Side", "roles": "head_side",
                                      "url": "http://192.168.0.50", "transport": "udp"})
    assert config.roles == ["head_side"] and config.enabled is True
    assert config.options == {"url": "http://192.168.0.50", "transport": "udp"}
    assert camera_config_from_dict(config.to_dict()) == config

    for bad in ({"id": "Side Cam", "kind": "uvc"}, {"id": "", "kind": "uvc"}, {"id": "a", "kind": "telepathy"},
                {"id": "a", "kind": "uvc", "roles": [1]}, "not a mapping"):
        with pytest.raises(ValueError):
            camera_config_from_dict(bad)


def test_camera_list_round_trips_and_a_missing_file_means_no_cameras(tmp_path, monkeypatch):
    path = tmp_path / "nested" / "cameras.local.yaml"
    monkeypatch.setenv("PYBRAVO_CAMERAS_FILE", str(path))
    assert cameras_file() == path and load_camera_configs() == []

    configs = [CameraConfig("side", "mjpeg_http", options={"url": "http://192.168.0.50"}),
               CameraConfig("pattern", "synthetic", enabled=False)]
    save_camera_configs(configs)
    assert load_camera_configs() == configs
    assert yaml.safe_load(path.read_text())["cameras"][1] == {"id": "pattern", "kind": "synthetic", "enabled": False}


def test_camera_list_rejects_duplicates_and_a_file_without_a_cameras_list(tmp_path):
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras:\n  - {id: a, kind: synthetic}\n  - {id: a, kind: synthetic}\n")
    with pytest.raises(ValueError, match="more than once"):
        load_camera_configs(path)
    path.write_text("something: else\n")
    with pytest.raises(ValueError, match="'cameras' list"):
        load_camera_configs(path)


def test_shipped_example_camera_list_is_valid():
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "config" / "cameras.example.yaml"
    assert [config.id for config in load_camera_configs(example)] == ["side", "top", "pattern"]


def test_cameras_are_not_part_of_the_profile_that_approvals_hash():
    # The whole profile is hashed into protocol approvals. A camera's address
    # changing must not invalidate them, so cameras live outside the profile.
    assert set(BravoProfile.default()._to_dict()["vision"]) == {"enabled", "service_url", "sdk_root"}


# -- hub -------------------------------------------------------------------


def test_hub_lists_every_camera_including_disabled_and_broken_ones(hub):
    listing = {item["id"]: item for item in hub.list()}
    assert list(listing) == ["side", "top", "off", "bad"]
    assert listing["side"]["name"] == "Side" and listing["side"]["enabled"] is True
    assert listing["off"]["enabled"] is False and listing["off"]["last_error"] == "disabled"
    assert listing["bad"]["last_error"] == "no such device" and listing["bad"]["connected"] is False

    assert hub.get("side").id == "side" and hub.knows("bad")
    with pytest.raises(KeyError):
        hub.get("bad")
    assert [source.id for source in hub.with_role("deck_overview")] == ["top"]


def test_hub_set_configs_keeps_unchanged_cameras_running_and_restarts_changed_ones(hub):
    side, top = hub.get("side"), hub.get("top")
    hub.set_configs([CameraConfig("top", "synthetic", roles=["deck_overview", "depth"]),
                     CameraConfig("side", "synthetic", name="Side", roles=["head_side"]),
                     CameraConfig("new", "synthetic")])

    assert [config.id for config in hub.configs()] == ["top", "side", "new"]
    assert hub.get("side") is side and not side.stopped       # unchanged entry
    assert hub.get("top") is not top and top.stopped          # changed entry
    assert hub.get("new").id == "new" and not hub.knows("off")


def test_hub_add_replace_remove_and_stop(hub):
    old = hub.get("side")
    hub.add(CameraConfig("side", "synthetic", name="Renamed"))
    assert old.stopped and hub.get("side").name == "Renamed"

    assert hub.remove("side") is True and hub.remove("side") is False
    assert not hub.knows("side")

    top = hub.get("top")
    hub.stop()
    assert top.stopped
    with pytest.raises(KeyError):
        hub.get("top")


# -- routes ----------------------------------------------------------------


async def test_listing_and_status_routes(hub):
    listing = await hub_api.list_cameras()
    assert [camera["id"] for camera in listing["cameras"]] == ["side", "top", "off", "bad"]
    assert (await hub_api.camera_status("side"))["kind"] == "stub"

    with pytest.raises(HTTPException) as unknown:
        await hub_api.camera_status("nope")
    with pytest.raises(HTTPException) as not_running:
        await hub_api.camera_status("bad")
    assert (unknown.value.status_code, not_running.value.status_code) == (404, 503)


async def test_frame_route_returns_the_newest_frame_with_its_stamps(hub):
    with pytest.raises(HTTPException) as empty:
        await hub_api.camera_frame("side")
    assert empty.value.status_code == 503

    hub.get("side").push(3)
    response = await hub_api.camera_frame("side")
    assert response.media_type == "image/jpeg" and response.body == frame_jpeg(3)
    assert response.headers["x-frame-seq"] == "3" and float(response.headers["x-captured-at"]) > 0


async def test_frame_route_selects_by_time_and_refuses_a_stale_frame(hub):
    source = hub.get("side")
    now = time.time()
    for offset in (-3.0, -2.0, -1.0):
        source.push(at=now + offset)

    after = await hub_api.camera_frame("side", at=now - 2.5)
    assert after.headers["x-frame-seq"] == "2" and after.headers["x-frame-offset-ms"] == "500"
    # Nothing was captured after this moment, so the nearest earlier frame is returned.
    nearest = await hub_api.camera_frame("side", at=now - 0.2)
    assert nearest.headers["x-frame-seq"] == "3" and nearest.headers["x-frame-offset-ms"] == "-800"

    with pytest.raises(HTTPException) as stale:
        await hub_api.camera_frame("side", at=now + 5, max_stale_ms=1000)
    assert stale.value.status_code == 503
    with pytest.raises(HTTPException):
        await hub_api.camera_frame("side", max_stale_ms=500)


async def test_frame_route_waits_briefly_for_a_frame_after_the_requested_time(hub):
    source = hub.get("side")
    moment = time.time()
    source.push(at=moment - 1.0)

    async def late_frame():
        await asyncio.sleep(0.05)
        source.push()

    asyncio.get_running_loop().create_task(late_frame())
    response = await hub_api.camera_frame("side", at=moment, wait_ms=1000)
    assert response.headers["x-frame-seq"] == "2"


async def test_still_and_control_routes(hub):
    still = await hub_api.camera_still("side", framesize="uxga")
    assert still.body == frame_jpeg(900)
    with pytest.raises(HTTPException) as bad:
        await hub_api.camera_still("side", framesize="bogus")
    assert bad.value.status_code == 503

    result = await hub_api.camera_control("side", hub_api.ControlRequest(var="quality", val="14"))
    assert result == {"ok": True, "camera": {"quality": "14"}} and hub.get("side").controls == [("quality", "14")]


async def test_stream_route_sends_each_new_frame_once(hub):
    source = hub.get("side")
    source.push()
    response = await hub_api.camera_stream("side")
    assert response.media_type.startswith("multipart/x-mixed-replace")

    chunks = []
    iterator = response.body_iterator
    chunks.append(await asyncio.wait_for(iterator.__anext__(), 2))
    source.push(2)                       # two frames arrive before the reader asks again
    chunks.append(await asyncio.wait_for(iterator.__anext__(), 2))
    await iterator.aclose()

    import io

    parts = list(MjpegReader(io.BytesIO(b"".join(chunks)), hub_api.STREAM_BOUNDARY))
    assert [part.seq for part in parts] == [1, 3]     # newest wins; frame 2 is skipped


async def test_frame_updates_respect_a_frame_rate_cap(hub):
    source = hub.get("side")
    updates = hub_api.frame_updates(source, fps=20)
    source.push()
    await asyncio.wait_for(updates.__anext__(), 2)
    started = time.monotonic()
    source.push()
    await asyncio.wait_for(updates.__anext__(), 2)
    await updates.aclose()
    assert time.monotonic() - started >= 0.03


async def test_websocket_route_sends_frame_messages_and_refuses_an_unknown_camera(hub):
    class FakeWebSocket:
        def __init__(self):
            self.accepted, self.closed, self.sent = False, None, []

        async def accept(self):
            self.accepted = True

        async def close(self, code=1000, reason=""):
            self.closed = code

        async def send_bytes(self, data):
            self.sent.append(data)
            if len(self.sent) == 2:
                raise RuntimeError("client went away")

    source = hub.get("side")
    source.push()
    socket = FakeWebSocket()
    task = asyncio.get_running_loop().create_task(hub_api.camera_socket(socket, "side"))
    await asyncio.sleep(0.05)
    source.push()
    await asyncio.wait_for(task, 3)
    assert socket.accepted and [unpack_frame_message(m)[1] for m in socket.sent] == [1, 2]
    assert unpack_frame_message(socket.sent[0])[2] == frame_jpeg(1)

    missing = FakeWebSocket()
    await hub_api.camera_socket(missing, "nope")
    assert missing.closed == 4404 and not missing.accepted


async def test_add_remove_and_reload_routes_persist_the_camera_list(hub, monkeypatch):
    monkeypatch.setattr(hub, "_factory", StubSource)
    added = await hub_api.camera_add({"id": "extra", "kind": "synthetic", "name": "Extra"})
    assert "extra" in [camera["id"] for camera in added["cameras"]]
    assert "extra" in [config.id for config in load_camera_configs()]

    with pytest.raises(HTTPException) as invalid:
        await hub_api.camera_add({"id": "Bad Id", "kind": "synthetic"})
    assert invalid.value.status_code == 400

    await hub_api.camera_remove("extra")
    assert "extra" not in [config.id for config in load_camera_configs()]
    with pytest.raises(HTTPException) as missing:
        await hub_api.camera_remove("extra")
    assert missing.value.status_code == 404

    save_camera_configs([CameraConfig("only", "synthetic")])
    reloaded = await hub_api.cameras_reload()
    assert [camera["id"] for camera in reloaded["cameras"]] == ["only"]


async def test_discover_route_marks_cameras_that_are_already_configured(hub, monkeypatch):
    hub.add(CameraConfig("net", "mjpeg_http", options={"url": "http://192.168.0.50/"}))
    monkeypatch.setattr(hub_api, "discover_cameras", lambda timeout_s: [
        {"id": "aa", "name": "xiaocam-aa", "base_url": "http://192.168.0.50"},
        {"id": "bb", "name": "xiaocam-bb", "base_url": "http://192.168.0.51"},
    ])
    found = (await hub_api.cameras_discover(hub_api.DiscoverRequest(timeout_s=0.2)))["cameras"]
    assert [(camera["id"], camera["configured_as"]) for camera in found] == [("aa", "net"), ("bb", None)]
