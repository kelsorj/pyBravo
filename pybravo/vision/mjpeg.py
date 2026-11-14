"""Read and write a multipart JPEG stream using only the standard library.

A network camera sends video as ``multipart/x-mixed-replace``: an endless
sequence of parts, each one JPEG with a few headers. This module splits that
byte stream back into frames. It never decodes an image, so it can be used
where no image library is installed.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import BinaryIO

_SOI = b"\xff\xd8"
_EOI = b"\xff\xd9"

# A single frame larger than this is treated as a broken stream rather than
# buffered without limit.
MAX_FRAME_BYTES = 16 * 1024 * 1024


class MjpegError(Exception):
    """The stream ended or could not be parsed."""


@dataclass(frozen=True)
class MjpegPart:
    """One frame from the stream, with the headers that came with it."""

    jpeg: bytes
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def seq(self) -> int | None:
        """The camera's frame counter, when it sends one."""
        try:
            return int(self.headers["x-seq"])
        except (KeyError, ValueError):
            return None

    @property
    def timestamp(self) -> float | None:
        """The camera's own clock for this frame in seconds, when it sends one."""
        try:
            return float(self.headers["x-timestamp"])
        except (KeyError, ValueError):
            return None


def boundary_from_content_type(content_type: str | None) -> bytes | None:
    """The multipart boundary named in a ``Content-Type`` header, if any."""
    if not content_type:
        return None
    for piece in content_type.split(";")[1:]:
        name, _, value = piece.strip().partition("=")
        if name.strip().lower() == "boundary":
            value = value.strip().strip('"')
            # Some senders include the leading dashes in the parameter.
            value = value.lstrip("-")
            return value.encode("latin-1") if value else None
    return None


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from a JPEG's frame header, without decoding it."""
    if data[:2] != _SOI:
        return None
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack(">HH", data[index + 5:index + 9])
            return width, height
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        (length,) = struct.unpack(">H", data[index + 2:index + 4])
        index += 2 + length
    return None


def format_part(jpeg: bytes, boundary: bytes, headers: dict[str, str] | None = None) -> bytes:
    """One stream part, ready to write: boundary, headers, then the JPEG."""
    lines = [b"\r\n--" + boundary, b"Content-Type: image/jpeg", b"Content-Length: %d" % len(jpeg)]
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}".encode("latin-1"))
    return b"\r\n".join(lines) + b"\r\n\r\n" + jpeg


class MjpegReader:
    """Iterate the frames of a multipart JPEG stream.

    ``stream`` is anything with ``read(n)`` returning bytes, such as an HTTP
    response. Pass the boundary from the response's ``Content-Type``; without
    one the reader falls back to scanning for JPEG start and end markers.
    """

    def __init__(
        self,
        stream: BinaryIO,
        boundary: bytes | None = None,
        *,
        chunk_size: int = 16384,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        self._stream = stream
        # read1 returns what has arrived; read would wait for a full chunk,
        # which holds a finished frame back until the next one fills it.
        self._read = getattr(stream, "read1", None) or stream.read
        self._marker = (b"--" + boundary) if boundary else None
        self._chunk_size = chunk_size
        self._max_frame_bytes = max_frame_bytes
        self._buffer = bytearray()

    def __iter__(self) -> Iterator[MjpegPart]:
        while True:
            part = self.read_part()
            if part is None:
                return
            yield part

    def read_part(self) -> MjpegPart | None:
        """The next frame, or ``None`` when the stream has ended cleanly."""
        if self._marker is None:
            return self._read_by_markers()
        return self._read_by_boundary()

    def _fill(self) -> bool:
        chunk = self._read(self._chunk_size)
        if not chunk:
            return False
        self._buffer.extend(chunk)
        if len(self._buffer) > self._max_frame_bytes:
            raise MjpegError("Stream frame exceeds the maximum frame size")
        return True

    def _read_by_boundary(self) -> MjpegPart | None:
        marker = self._marker
        assert marker is not None
        while True:
            start = self._buffer.find(marker)
            if start >= 0:
                break
            # Keep only a tail that could still hold a split marker.
            del self._buffer[:max(0, len(self._buffer) - len(marker))]
            if not self._fill():
                return None
        del self._buffer[:start + len(marker)]

        while True:
            header_end = self._buffer.find(b"\r\n\r\n")
            if header_end >= 0:
                break
            if not self._fill():
                return None
        headers = _parse_headers(bytes(self._buffer[:header_end]))
        del self._buffer[:header_end + 4]

        length = headers.get("content-length")
        if length is not None and length.isdigit():
            size = int(length)
            if size > self._max_frame_bytes:
                raise MjpegError("Stream frame exceeds the maximum frame size")
            while len(self._buffer) < size:
                if not self._fill():
                    return None
            jpeg = bytes(self._buffer[:size])
            del self._buffer[:size]
            return MjpegPart(jpeg, headers)

        # No length: the frame runs up to the next boundary.
        while True:
            end = self._buffer.find(b"\r\n" + marker)
            if end >= 0:
                break
            if not self._fill():
                return None
        jpeg = bytes(self._buffer[:end])
        del self._buffer[:end]
        return MjpegPart(jpeg, headers)

    def _read_by_markers(self) -> MjpegPart | None:
        while True:
            start = self._buffer.find(_SOI)
            if start >= 0:
                end = self._buffer.find(_EOI, start + 2)
                if end >= 0:
                    jpeg = bytes(self._buffer[start:end + 2])
                    del self._buffer[:end + 2]
                    return MjpegPart(jpeg, {})
            if not self._fill():
                return None


def _parse_headers(block: bytes) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in block.split(b"\r\n"):
        name, separator, value = line.partition(b":")
        if separator:
            headers[name.strip().lower().decode("latin-1")] = value.strip().decode("latin-1")
    return headers
