"""The live camera view and the camera panel in the web UI.

The logic lives in browser JavaScript. These tests run the real source under
Node: the view's helpers are imported from ``frontend/src/camera-view.js``,
and the panel's pure functions are cut out of ``frontend/src/main.js``. They
skip when Node is unavailable.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from pybravo.vision.frames import Frame, pack_frame_message

ROOT = Path(__file__).resolve().parents[1]
CAMERA_VIEW = ROOT / "frontend" / "src" / "camera-view.js"
MAIN_JS = ROOT / "frontend" / "src" / "main.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def _node_module(script: str, *args: str):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, *args],
        capture_output=True, text=True, timeout=30, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _view(expression: str, *args: str):
    return _node_module(
        f"import * as view from {json.dumps(CAMERA_VIEW.as_uri())};\n"
        f"const args = process.argv.slice(1);\n"
        f"console.log(JSON.stringify({expression}));",
        *args,
    )


def _panel(expression: str):
    source = MAIN_JS.read_text(encoding="utf-8")
    extracted = []
    for name in ("cameraOptionLabel", "chooseCamera", "cameraConfigFromDiscovery"):
        match = re.search(rf"function {name}\([^)]*\) \{{[\s\S]*?\n\}}", source)
        assert match, f"{name} not found in main.js"
        extracted.append(match.group(0))
    return _node_module("\n".join(extracted) + f"\nconsole.log(JSON.stringify({expression}));")


def test_a_frame_message_packed_by_the_server_is_read_by_the_page():
    """The byte layout is shared by Python and JavaScript; this pins both ends to it."""
    frame = Frame(b"\xff\xd8picture\xff\xd9", 4242, 1794000000.125, 1794000000.2)
    message = pack_frame_message(frame)
    assert message[:12] == struct.pack(">dI", 1794000000.125, 4242)

    parsed = _view(
        "(() => { const bytes = Uint8Array.from(Buffer.from(args[0], 'hex'));"
        " const frame = view.parseFrameMessage(bytes.buffer);"
        " return [frame.capturedAt, frame.seq, Buffer.from(frame.jpeg).toString('hex')]; })()",
        message.hex(),
    )
    assert parsed == [1794000000.125, 4242, frame.jpeg.hex()]


def test_messages_that_are_not_frames_are_ignored():
    assert _view("[view.parseFrameMessage(new ArrayBuffer(12)), view.parseFrameMessage('text'),"
                 " view.parseFrameMessage(null)]") == [None, None, None]


def test_reconnect_delay_doubles_from_half_a_second_and_stops_at_five():
    assert _view("[0, 1, 2, 3, 4, 50, -3, 'x'].map(view.nextReconnectDelay)") == [
        500, 1000, 2000, 4000, 5000, 5000, 500, 500,
    ]


def test_socket_address_follows_the_server_address():
    assert _view("[view.cameraSocketUrl('http://bravo.local:8000', 'side'),"
                 " view.cameraSocketUrl('https://lab.example/app?x=1#y', 'deck cam')]") == [
        "ws://bravo.local:8000/ws/vision/side",
        "wss://lab.example/ws/vision/deck%20cam",
    ]


def test_video_port_address_is_plain_ws_on_the_same_host_and_unavailable_over_https():
    assert _view("[view.videoSocketUrl('http://bravo.local:8000/x?y=1', 8001, 'side'),"
                 " view.videoSocketUrl('http://192.168.1.5:8000', 9100, 'deck cam'),"
                 " view.videoSocketUrl('https://lab.example', 8001, 'side'),"
                 " view.videoSocketUrl('http://bravo.local:8000', null, 'side'),"
                 " view.videoSocketUrl('http://bravo.local:8000', '8001', 'side'),"
                 " view.videoSocketUrl('http://bravo.local:8000', 0, 'side')]") == [
        "ws://bravo.local:8001/vision/side",
        "ws://192.168.1.5:9100/vision/deck%20cam",
        None, None, None, None,
    ]


def test_view_uses_the_video_port_until_it_fails_then_the_main_socket():
    assert _view("[view.chooseSocket('http://bravo.local:8000', 'side', 8001, false),"
                 " view.chooseSocket('http://bravo.local:8000', 'side', 8001, true),"
                 " view.chooseSocket('http://bravo.local:8000', 'side', null, false),"
                 " view.chooseSocket('https://lab.example', 'side', 8001, false)]") == [
        {"url": "ws://bravo.local:8001/vision/side", "direct": True},
        {"url": "ws://bravo.local:8000/ws/vision/side", "direct": False},
        {"url": "ws://bravo.local:8000/ws/vision/side", "direct": False},
        {"url": "wss://lab.example/ws/vision/side", "direct": False},
    ]


def test_video_port_is_asked_for_once_and_a_failed_ask_is_repeated():
    result = _view("""await (async () => {
        const calls = [];
        const answer = (status, body) => async (url) => {
            calls.push(url);
            return { ok: status === 200, status, json: async () => body };
        };
        const down = async (url) => { calls.push(url); throw new Error('unreachable'); };
        const out = [];
        out.push(await view.lookUpVideoPort('http://a:8000', down));                    // server away: ask again later
        out.push(await view.lookUpVideoPort('http://a:8000', answer(503, {})));         // busy: ask again later
        out.push(await view.lookUpVideoPort('http://a:8000', answer(200, {port: 8001})));
        out.push(await view.lookUpVideoPort('http://a:8000', down));                    // remembered
        out.push(await view.lookUpVideoPort('http://old:8000', answer(404, {})));       // a server without the route
        out.push(await view.lookUpVideoPort('http://old:8000', answer(200, {port: 8001})));
        out.push(await view.lookUpVideoPort('http://off:8000', answer(200, {port: null})));
        return { out, calls };
    })()""")
    assert result["out"] == [None, None, 8001, 8001, None, None, None]
    assert result["calls"] == ["http://a:8000/api/vision/video"] * 3 + [
        "http://old:8000/api/vision/video", "http://off:8000/api/vision/video",
    ]


def test_status_line_reports_rate_and_delay_and_hides_a_meaningless_delay():
    assert _view("[view.frameRate([0, 100, 200, 300]), view.frameRate([5]), view.frameRate([7, 7])]") == [10, 0, 0]
    assert _view("[view.describeLive(17.4, 96.2), view.describeLive(4.25, 150),"
                 " view.describeLive(12, -40), view.describeLive(12, 3600000), view.describeLive(12, NaN)]") == [
        "Live · 17 fps · 96 ms behind",
        "Live · 4.3 fps · 150 ms behind",
        "Live · 12 fps",
        "Live · 12 fps",
        "Live · 12 fps",
    ]


def test_camera_dropdown_label_says_what_state_the_camera_is_in():
    labels = _panel("""[
        cameraOptionLabel({id: 'side', name: 'Side camera', connected: true, width: 800, height: 600, fps: 17.4}),
        cameraOptionLabel({id: 'top', connected: false, last_error: 'could not be opened'}),
        cameraOptionLabel({id: 'pattern', name: 'Test pattern', enabled: false}),
        cameraOptionLabel({id: 'new', name: 'New', connected: true, fps: 0}),
    ]""")
    assert labels == ["Side camera 800×600 17 fps", "top (no picture)", "Test pattern (off)", "New"]


def test_camera_choice_keeps_the_current_one_then_prefers_one_with_a_picture():
    cameras = "[{id: 'a', connected: false}, {id: 'b', connected: true}, {id: 'c', connected: true}]"
    assert _panel(f"""[
        chooseCamera({cameras}, 'c'),
        chooseCamera({cameras}, 'gone'),
        chooseCamera({cameras}, ''),
        chooseCamera([{{id: 'a', connected: false}}], null),
        chooseCamera([], 'a'),
        chooseCamera(null, 'a'),
    ]""") == ["c", "b", "b", "a", None, None]


def test_a_discovered_camera_becomes_a_valid_camera_entry():
    from pybravo.vision.config import camera_config_from_dict

    entry = _panel("""cameraConfigFromDiscovery({
        id: '68ee8f4713ec', name: 'XiaoCam 4713EC!', base_url: 'http://192.168.2.2', ip: '192.168.2.2',
    })""")
    assert entry == {"id": "xiaocam-4713ec", "kind": "mjpeg_http", "name": "XiaoCam 4713EC!",
                     "url": "http://192.168.2.2", "roles": []}
    config = camera_config_from_dict(entry)       # the server accepts what the page builds
    assert config.kind == "mjpeg_http" and config.options == {"url": "http://192.168.2.2"}


def test_pages_load_the_view_before_the_code_that_uses_it():
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert index.index("/static/src/camera-view.js?v=") < index.index("/static/src/main.js?v=")
    assert 'id="camera-view"' in index and 'id="cameras-section"' in index

    assistant = (ROOT / "frontend" / "protocol_assistant.html").read_text(encoding="utf-8")
    assert "/static/src/camera-view.js?v=" in assistant and 'id="agent-camera-live"' in assistant


# -- Vision Calibration page ----------------------------------------------

CALIBRATION = ROOT / "frontend" / "vision_calibration.html"


def test_calibration_page_shows_every_camera_and_does_not_wait_for_the_page_to_finish_loading():
    html = CALIBRATION.read_text(encoding="utf-8")
    assert "/static/src/camera-view.js?v=" in html and 'id="cameras-grid"' in html
    # The page holds an endless preview stream, so the window's load event
    # never fires. The camera list must not depend on it.
    assert "document.addEventListener('DOMContentLoaded', refreshCameras)" in html
    assert "addEventListener('load', refreshCameras)" not in html


def test_calibration_page_inline_script_is_valid_javascript(tmp_path):
    html = CALIBRATION.read_text(encoding="utf-8")
    scripts = re.findall(r"<script>([\s\S]*?)</script>", html)
    assert scripts
    for index, script in enumerate(scripts):
        path = tmp_path / f"inline_{index}.js"
        path.write_text(script, encoding="utf-8")
        result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr


def test_camera_tile_title_says_what_the_camera_is_for_and_why_it_has_no_picture():
    html = CALIBRATION.read_text(encoding="utf-8")
    match = re.search(r"function cameraTileTitle\(camera\) \{[\s\S]*?\n    \}", html)
    assert match
    titles = _node_module(match.group(0) + """
console.log(JSON.stringify([
    cameraTileTitle({id: 'side', name: 'Side camera', roles: ['head_side'], connected: true}),
    cameraTileTitle({id: 'top', name: 'Deck camera', roles: ['deck_overview'], enabled: false}),
    cameraTileTitle({id: 'usb', connected: false, last_error: 'USB video device 0 could not be opened'}),
    cameraTileTitle({id: 'new', connected: false}),
]));""")
    assert titles == [
        "Side camera · head_side",
        "Deck camera · deck_overview · switched off",
        "usb · no picture: USB video device 0 could not be opened",
        "new · no picture",
    ]
