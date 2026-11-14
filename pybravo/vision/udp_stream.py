"""Receive camera video sent as UDP datagrams.

A camera that offers UDP video cuts each JPEG into datagrams that fit one
network packet and sends them to whoever subscribed. It is faster than the
HTTP stream on small boards whose TCP stack keeps only a few packets in
flight, and a lost packet costs one frame instead of stalling the stream.

Uses only the standard library. The wire format is in
``docs/camera-firmware.md``.
"""

from __future__ import annotations

import logging
import socket
import struct
import time
from collections.abc import Iterator
from dataclasses import dataclass

from pybravo.vision.discovery import DISCOVERY_PORT

logger = logging.getLogger(__name__)

SUBSCRIBE_PROBE = b"pybravo-camera-subscribe/1"
UNSUBSCRIBE_PROBE = b"pybravo-camera-unsubscribe/1"

MAGIC = b"PBCV"
VERSION = 1
HEADER = struct.Struct(">4sBBHHHIIQ")
MAX_PAYLOAD_BYTES = 1400

# A subscription lapses on the camera after three seconds without a repeat.
KEEPALIVE_INTERVAL_S = 1.0

# A frame larger than this is treated as a corrupt header.
MAX_FRAME_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Fragment:
    """One datagram: a piece of one frame."""

    seq: int
    index: int
    count: int
    frame_length: int
    timestamp_us: int
    payload: bytes


@dataclass(frozen=True)
class UdpFrame:
    """One whole frame, put back together."""

    jpeg: bytes
    seq: int
    timestamp: float  # the camera's own clock, in seconds


def build_fragments(jpeg: bytes, seq: int, timestamp_us: int, payload_bytes: int = MAX_PAYLOAD_BYTES) -> list[bytes]:
    """The datagrams a camera sends for one frame."""
    count = max(1, (len(jpeg) + payload_bytes - 1) // payload_bytes)
    datagrams = []
    for index in range(count):
        payload = jpeg[index * payload_bytes:(index + 1) * payload_bytes]
        header = HEADER.pack(MAGIC, VERSION, 0, index, count, len(payload), seq, len(jpeg), timestamp_us)
        datagrams.append(header + payload)
    return datagrams


def parse_fragment(datagram: bytes) -> Fragment | None:
    """A fragment from one datagram, or ``None`` if it is not a valid one."""
    if len(datagram) < HEADER.size:
        return None
    magic, version, _reserved, index, count, length, seq, frame_length, timestamp_us = HEADER.unpack_from(datagram)
    if magic != MAGIC or version != VERSION:
        return None
    if count == 0 or index >= count or frame_length == 0 or frame_length > MAX_FRAME_BYTES:
        return None
    payload = datagram[HEADER.size:]
    if len(payload) != length:
        return None
    return Fragment(seq, index, count, frame_length, timestamp_us, payload)


class FrameAssembler:
    """Puts fragments back into frames, one frame at a time.

    Fragments of a frame arrive together, so only the newest frame is kept.
    When a fragment of a newer frame arrives the unfinished older one is
    abandoned and counted as incomplete; a late fragment of an older frame is
    ignored.
    """

    def __init__(self) -> None:
        self._seq: int | None = None
        self._count = 0
        self._frame_length = 0
        self._timestamp_us = 0
        self._parts: dict[int, bytes] = {}
        self._last_complete_seq: int | None = None
        self.frames = 0
        self.incomplete = 0

    def add(self, fragment: Fragment) -> UdpFrame | None:
        """Take one fragment; return a frame when it completes one."""
        if self._last_complete_seq is not None and fragment.seq <= self._last_complete_seq:
            return None
        if self._seq is None or fragment.seq > self._seq:
            if self._seq is not None and self._parts:
                self.incomplete += 1
            self._seq = fragment.seq
            self._count = fragment.count
            self._frame_length = fragment.frame_length
            self._timestamp_us = fragment.timestamp_us
            self._parts = {}
        elif fragment.seq < self._seq:
            return None
        if fragment.count != self._count or fragment.frame_length != self._frame_length:
            return None

        self._parts[fragment.index] = fragment.payload
        if len(self._parts) < self._count:
            return None

        jpeg = b"".join(self._parts[index] for index in range(self._count))
        seq = self._seq
        self._parts = {}
        self._last_complete_seq = seq
        if len(jpeg) != self._frame_length:
            self.incomplete += 1
            return None
        self.frames += 1
        return UdpFrame(jpeg, seq, self._timestamp_us / 1_000_000.0)


class UdpFrameReceiver:
    """Subscribe to a camera's UDP video and iterate its frames.

    The subscription is repeated every second for as long as frames are being
    read, and withdrawn on ``close``. Use as a context manager.
    """

    def __init__(
        self,
        host: str,
        port: int = DISCOVERY_PORT,
        *,
        fps: int | None = None,
        local_ip: str | None = None,
        timeout_s: float = 3.0,
    ) -> None:
        self._camera = (host, port)
        self._fps = fps
        self._timeout_s = timeout_s
        self._assembler = FrameAssembler()
        self._last_subscribe = 0.0
        self.datagrams = 0
        self.bytes = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # A frame is dozens of datagrams sent back to back.
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except OSError:
            pass
        self._sock.bind((local_ip or "", 0))

    @property
    def frames(self) -> int:
        return self._assembler.frames

    @property
    def incomplete(self) -> int:
        """Frames abandoned because a datagram never arrived."""
        return self._assembler.incomplete

    def _subscribe(self) -> None:
        message = SUBSCRIBE_PROBE
        if self._fps:
            message += b" fps=%d" % self._fps
        self._sock.sendto(message, self._camera)
        self._last_subscribe = time.monotonic()

    def read_frame(self) -> UdpFrame | None:
        """The next whole frame, or ``None`` if none arrives within the timeout."""
        deadline = time.monotonic() + self._timeout_s
        while True:
            now = time.monotonic()
            if now - self._last_subscribe >= KEEPALIVE_INTERVAL_S:
                self._subscribe()
            remaining = deadline - now
            if remaining <= 0:
                return None
            self._sock.settimeout(min(remaining, KEEPALIVE_INTERVAL_S))
            try:
                datagram, sender = self._sock.recvfrom(HEADER.size + MAX_PAYLOAD_BYTES + 64)
            except (TimeoutError, socket.timeout):
                continue
            if sender[0] != self._camera[0]:
                continue
            self.datagrams += 1
            self.bytes += len(datagram)
            fragment = parse_fragment(datagram)
            if fragment is None:
                continue
            frame = self._assembler.add(fragment)
            if frame is not None:
                return frame

    def __iter__(self) -> Iterator[UdpFrame]:
        while True:
            frame = self.read_frame()
            if frame is None:
                return
            yield frame

    def close(self) -> None:
        try:
            self._sock.sendto(UNSUBSCRIBE_PROBE, self._camera)
        except OSError as exc:
            logger.debug("Could not withdraw the camera subscription: %s", exc)
        self._sock.close()

    def __enter__(self) -> UdpFrameReceiver:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
