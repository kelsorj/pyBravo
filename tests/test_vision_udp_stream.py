"""UDP camera video: the datagram format, reassembly, and the receiver."""

import time

import pytest

from pybravo.vision.udp_stream import (
    HEADER,
    MAGIC,
    Fragment,
    FrameAssembler,
    UdpFrameReceiver,
    build_fragments,
    parse_fragment,
)
from tests.fakes.fake_camera_device import FakeCameraDevice, frame_jpeg, frame_seq


def _fragments(seq, payload_bytes=100):
    return [parse_fragment(d) for d in build_fragments(frame_jpeg(seq), seq, seq * 1_000_000, payload_bytes)]


def test_fragments_round_trip_and_split_at_the_payload_size():
    jpeg = frame_jpeg(7)
    datagrams = build_fragments(jpeg, 7, 1_500_000, payload_bytes=100)

    assert len(datagrams) == -(-len(jpeg) // 100)
    assert all(len(d) <= HEADER.size + 100 for d in datagrams)
    fragments = [parse_fragment(d) for d in datagrams]
    assert [f.index for f in fragments] == list(range(len(datagrams)))
    assert {f.count for f in fragments} == {len(datagrams)}
    assert {(f.seq, f.frame_length, f.timestamp_us) for f in fragments} == {(7, len(jpeg), 1_500_000)}
    assert b"".join(f.payload for f in fragments) == jpeg


@pytest.mark.parametrize(
    "datagram",
    [
        b"",
        b"short",
        b"XXXX" + bytes(HEADER.size),
        HEADER.pack(MAGIC, 2, 0, 0, 1, 3, 1, 3, 0) + b"abc",   # unknown version
        HEADER.pack(MAGIC, 1, 0, 0, 0, 3, 1, 3, 0) + b"abc",   # no fragments
        HEADER.pack(MAGIC, 1, 0, 2, 2, 3, 1, 3, 0) + b"abc",   # index past the count
        HEADER.pack(MAGIC, 1, 0, 0, 1, 5, 1, 5, 0) + b"abc",   # payload shorter than stated
        HEADER.pack(MAGIC, 1, 0, 0, 1, 3, 1, 0, 0) + b"abc",   # zero-length frame
    ],
)
def test_datagrams_that_are_not_valid_fragments_are_rejected(datagram):
    assert parse_fragment(datagram) is None


def test_assembler_completes_a_frame_whatever_order_its_fragments_arrive_in():
    assembler = FrameAssembler()
    fragments = _fragments(3)
    assert len(fragments) > 3

    results = [assembler.add(fragment) for fragment in reversed(fragments)]

    assert all(result is None for result in results[:-1])
    frame = results[-1]
    assert frame.jpeg == frame_jpeg(3) and frame.seq == 3 and frame.timestamp == 3.0
    assert (assembler.frames, assembler.incomplete) == (1, 0)


def test_assembler_abandons_an_unfinished_frame_when_a_newer_one_starts():
    assembler = FrameAssembler()
    for fragment in _fragments(1)[:-1]:          # one datagram of frame 1 never arrives
        assert assembler.add(fragment) is None
    done = [assembler.add(fragment) for fragment in _fragments(2)]

    assert done[-1].seq == 2
    assert (assembler.frames, assembler.incomplete) == (1, 1)


def test_assembler_ignores_late_and_repeated_fragments():
    assembler = FrameAssembler()
    first = _fragments(5)
    assert [assembler.add(f) for f in first][-1].seq == 5

    # A repeat of the finished frame, and a straggler from an older one.
    assert assembler.add(first[0]) is None
    assert assembler.add(_fragments(4)[0]) is None
    assert [assembler.add(f) for f in _fragments(6)][-1].seq == 6
    assert (assembler.frames, assembler.incomplete) == (2, 0)


def test_assembler_rejects_a_fragment_that_disagrees_about_the_frame():
    assembler = FrameAssembler()
    fragments = _fragments(9)
    assembler.add(fragments[0])
    liar = Fragment(9, 1, fragments[0].count + 1, fragments[0].frame_length, 0, b"x")
    assert assembler.add(liar) is None
    assert [assembler.add(f) for f in fragments[1:]][-1].seq == 9


def test_receiver_subscribes_reads_frames_and_withdraws():
    with FakeCameraDevice(fps=200) as camera:
        with UdpFrameReceiver("127.0.0.1", camera.udp_port, timeout_s=2.0) as receiver:
            frames = [receiver.read_frame() for _ in range(5)]
            assert camera.info()["udp_streaming"] is True

        assert [frame_seq(frame.jpeg) for frame in frames] == [frame.seq for frame in frames]
        assert [frame.seq for frame in frames] == sorted(frame.seq for frame in frames)
        assert frames[1].timestamp > frames[0].timestamp
        assert receiver.incomplete == 0 and receiver.datagrams >= 5

        # close() withdrew the subscription, so the camera stops sending.
        sent_at_close = camera.udp_frames_sent
        time.sleep(0.1)
        assert camera.udp_frames_sent <= sent_at_close + 1
        assert camera.info()["udp_streaming"] is False


def test_receiver_asks_for_a_frame_rate_and_counts_frames_it_could_not_complete():
    with FakeCameraDevice(fps=500, udp_drop_every=3) as camera:
        with UdpFrameReceiver("127.0.0.1", camera.udp_port, fps=100, timeout_s=2.0) as receiver:
            frames = [receiver.read_frame() for _ in range(6)]

    assert all(frame is not None for frame in frames)
    assert receiver.incomplete >= 2                      # every third frame lost a datagram
    seqs = [frame.seq for frame in frames]
    assert seqs == sorted(seqs) and len(set(seqs)) == 6


def test_receiver_returns_none_when_no_camera_answers():
    with UdpFrameReceiver("127.0.0.1", 9, timeout_s=0.3) as receiver:
        assert receiver.read_frame() is None
        assert list(receiver) == []
