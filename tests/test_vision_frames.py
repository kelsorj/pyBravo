"""The frame buffer and the frame message format."""

import threading
import time

import pytest

from pybravo.vision.frames import Frame, FrameRing, pack_frame_message, unpack_frame_message
from tests.fakes.fake_camera_device import FRAME_HEIGHT, FRAME_WIDTH, frame_jpeg


def _frame(seq, at, size=None):
    jpeg = frame_jpeg(seq) if size is None else b"\xff\xd8" + bytes(size)
    return Frame(jpeg, seq, at, at + 0.01)


def test_frame_reports_its_size_and_metadata_without_decoding():
    frame = Frame(frame_jpeg(3), 3, 100.0, 100.2, camera_seq=77, camera_time=12.5)
    assert frame.size == (FRAME_WIDTH, FRAME_HEIGHT)
    assert frame.meta() == {
        "seq": 3, "captured_at": 100.0, "received_at": 100.2, "camera_seq": 77, "camera_time": 12.5,
        "bytes": len(frame.jpeg), "width": FRAME_WIDTH, "height": FRAME_HEIGHT,
    }


def test_ring_drops_the_oldest_frames_by_bytes_and_by_age_but_keeps_the_newest():
    by_bytes = FrameRing(max_bytes=2500, max_age_s=1000)
    for seq in range(1, 6):
        by_bytes.append(_frame(seq, 100.0 + seq, size=1000))
    assert [by_bytes.window(0, 1e9)[i].seq for i in range(len(by_bytes))] == [4, 5]
    assert by_bytes.total_bytes == 2 * 1002

    by_age = FrameRing(max_bytes=10**9, max_age_s=2.0)
    for seq, at in ((1, 100.0), (2, 101.0), (3, 103.5)):
        by_age.append(_frame(seq, at))
    assert [frame.seq for frame in by_age.window(0, 1e9)] == [3]

    # One frame larger than the whole budget is still kept: a camera always has a latest frame.
    huge = FrameRing(max_bytes=10)
    huge.append(_frame(1, 5.0, size=1000))
    assert huge.latest().seq == 1 and len(huge) == 1


def test_ring_finds_frames_by_time():
    ring = FrameRing()
    assert ring.latest() is None and ring.nearest(1.0) is None and ring.first_after(1.0) is None
    for seq, at in ((1, 10.0), (2, 10.5), (3, 11.0)):
        ring.append(_frame(seq, at))

    assert ring.latest().seq == 3
    assert ring.nearest(10.4).seq == 2 and ring.nearest(0.0).seq == 1 and ring.nearest(99.0).seq == 3
    assert ring.first_after(10.1).seq == 2 and ring.first_after(11.0).seq == 3
    assert ring.first_after(11.1) is None
    assert [frame.seq for frame in ring.window(10.2, 11.0)] == [2, 3]


def test_wait_newer_returns_the_newest_frame_or_none_on_timeout():
    ring = FrameRing()
    started = time.monotonic()
    assert ring.wait_newer(None, 0.05) is None
    assert time.monotonic() - started >= 0.04

    ring.append(_frame(1, 1.0))
    assert ring.wait_newer(None, 0.05).seq == 1
    assert ring.wait_newer(1, 0.05) is None

    def later():
        time.sleep(0.05)
        ring.append(_frame(2, 2.0))
        ring.append(_frame(3, 3.0))

    threading.Thread(target=later, daemon=True).start()
    # A reader that fell behind is given the newest frame, not the next one.
    newest = ring.wait_newer(1, 2.0)
    assert newest.seq in (2, 3)
    time.sleep(0.1)
    assert ring.wait_newer(1, 0.05).seq == 3


def test_frame_message_round_trips_and_rejects_a_short_one():
    frame = Frame(frame_jpeg(9), 9, 1794000000.123456, 1794000000.2)
    captured_at, seq, jpeg = unpack_frame_message(pack_frame_message(frame))
    assert (captured_at, seq, jpeg) == (frame.captured_at, 9, frame.jpeg)
    with pytest.raises(ValueError):
        unpack_frame_message(b"short")
