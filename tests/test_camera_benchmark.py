"""The camera benchmark script, run against the fake camera."""

import json

from scripts import camera_benchmark as bench
from tests.fakes.fake_camera_device import FRAME_HEIGHT, FRAME_WIDTH, FakeCameraDevice


def _run(camera, **kwargs):
    targets = [("127.0.0.1", camera.udp_port)] if camera.api >= 2 else None
    # No real adapters: a test must not broadcast on the network it runs on.
    if camera.api >= 2:
        kwargs.setdefault("udp_port", camera.udp_port)
    return bench.run(camera.base_url, seconds=0.4, captures=3, discovery_targets=targets,
                     discovery_adapters=[], **kwargs)


def test_stream_measurement_reports_rate_size_and_no_drops():
    with FakeCameraDevice(fps=100) as camera:
        stream = bench.measure_stream(camera.stream_url, seconds=0.5)

    assert stream["error"] is None
    assert stream["frames"] >= 10
    assert 20 < stream["fps"] < 140
    assert stream["resolution"] == [FRAME_WIDTH, FRAME_HEIGHT]
    assert stream["has_content_length"] and stream["has_timestamp"] and stream["has_seq"]
    assert stream["dropped"] == 0
    assert stream["gap_ms"]["min"] <= stream["gap_ms"]["avg"] <= stream["gap_ms"]["max"]
    assert stream["mbit_s"] > 0


def test_stream_measurement_reports_a_camera_that_stops_or_is_absent():
    with FakeCameraDevice(drop_after=4) as camera:
        dropped = bench.measure_stream(camera.stream_url, seconds=2.0)
    assert dropped["frames"] == 4 and dropped["error"] == "stream ended"

    absent = bench.measure_stream("http://127.0.0.1:9/stream", seconds=0.2, timeout_s=0.5)
    assert absent["frames"] == 0 and absent["fps"] == 0.0 and absent["error"]


def test_capture_measurement_times_each_request_and_records_failures():
    with FakeCameraDevice(capture_delay_s=0.02) as camera:
        capture = bench.measure_capture(camera.base_url + "/capture", count=3)
    assert capture["ok"] == 3 and capture["errors"] == []
    assert capture["ms"]["min"] >= 20
    assert capture["resolution"] == [FRAME_WIDTH, FRAME_HEIGHT]
    assert capture["stamped"] is True

    failed = bench.measure_capture("http://127.0.0.1:9/capture", count=2, timeout_s=0.5)
    assert failed["ok"] == 0 and len(failed["errors"]) == 2 and failed["stamped"] is False


def test_version_two_camera_passes_every_contract_item():
    with FakeCameraDevice() as camera:
        report = _run(camera)

    assert report["camera"]["api"] == 2
    failed = [entry for entry in report["contract"] if not entry["ok"]]
    assert failed == []
    assert report["udp"]["frames"] > 5 and report["udp"]["incomplete"] == 0 and report["udp"]["error"] is None
    assert "UDP video" in bench.format_report(report)
    assert {entry["item"] for entry in report["contract"]} >= {
        "stream parts carry X-Seq",
        "answers the discovery broadcast",
        "/info has every field",
    }


def test_version_one_camera_is_measured_and_noted_not_failed():
    with FakeCameraDevice(api=1) as camera:
        report = _run(camera, stream_url=camera.stream_url)

    assert report["camera"]["api"] == 1
    assert report["udp"] is None and "UDP video" not in bench.format_report(report)
    by_item = {entry["item"]: entry for entry in report["contract"]}
    assert by_item["stream delivers frames"]["ok"]
    assert by_item["capture returns a JPEG"]["ok"]
    note = by_item["/info identifies the camera"]
    assert note["ok"] is False and note["required"] is False
    assert "stream parts carry X-Seq" not in by_item
    assert [entry for entry in report["contract"] if entry["required"] and not entry["ok"]] == []


def test_missing_content_length_and_silent_discovery_fail_the_contract():
    with FakeCameraDevice(omit_content_length=True) as camera:
        report = bench.run(camera.base_url, seconds=0.4, captures=1, discovery_targets=[("127.0.0.1", 9)],
                           discovery_adapters=[], udp_port=camera.udp_port)

    failed = {entry["item"] for entry in report["contract"] if entry["required"] and not entry["ok"]}
    assert failed == {"stream parts carry Content-Length", "answers the discovery broadcast"}


def test_report_text_names_the_measurements_and_marks_failures():
    with FakeCameraDevice(omit_content_length=True) as camera:
        report = bench.run(camera.base_url, seconds=0.3, captures=1, discovery_targets=[("127.0.0.1", 9)],
                           discovery_adapters=[], udp_port=camera.udp_port)
    text = bench.format_report(report)

    assert f"{FRAME_WIDTH}x{FRAME_HEIGHT}" in text
    assert "frame rate" in text and "fps" in text
    assert "[FAIL] stream parts carry Content-Length" in text
    assert "[pass] capture returns a JPEG" in text


def test_main_prints_json_and_returns_nonzero_for_an_unreachable_camera(capsys, monkeypatch):
    with FakeCameraDevice(api=1) as camera:
        code = bench.main([camera.base_url, "--seconds", "0.3", "--captures", "1", "--stream-url", camera.stream_url,
                           "--json"])
        report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["camera"]["api"] == 1 and report["stream"]["frames"] > 1

    assert bench.main(["http://127.0.0.1:9", "--seconds", "0.2"]) == 2
    assert "Could not reach the camera" in capsys.readouterr().err


def test_discover_mode_lists_cameras_or_says_none_answered(capsys, monkeypatch):
    monkeypatch.setattr(bench, "discover_cameras", lambda timeout: [
        {"name": "xiaocam-d4e5f6", "id": "a1b2c3d4e5f6", "base_url": "http://192.168.0.50", "firmware": "2.0.0",
         "adapter_ip": "192.168.0.10"},
    ])
    assert bench.main(["--discover"]) == 0
    out = capsys.readouterr().out
    assert "xiaocam-d4e5f6" in out and "via adapter 192.168.0.10" in out

    monkeypatch.setattr(bench, "discover_cameras", lambda timeout: [])
    assert bench.main(["--discover"]) == 1
    assert "No camera answered" in capsys.readouterr().out
