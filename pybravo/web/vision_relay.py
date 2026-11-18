"""Pass camera video from the vision service to browsers through this server.

Browsers talk to one origin, so a page opened on another machine works and
nothing extra has to be reachable. For each camera there is one connection to
the vision service however many people are watching, and it exists only while
somebody is.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import websockets

logger = logging.getLogger(__name__)

_FIRST_RETRY_S = 0.5
_MAX_RETRY_S = 5.0
_HTTP_LINE_LIMIT = 8192
_HTTP_HEADERS_LIMIT = 65536
_HTTP_READ_SIZE = 65536


class CameraRelay:
    """One camera's frames, fanned out to any number of local readers.

    Each reader has a one-slot queue: a reader that falls behind gets the
    newest frame, not a growing backlog.
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self._subscribers: set[asyncio.Queue[bytes]] = set()
        self._task: asyncio.Task | None = None
        self.connected = False

    def subscribe(self) -> asyncio.Queue[bytes]:
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
        self._subscribers.add(queue)
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())
        return queue

    def unsubscribe(self, queue: asyncio.Queue[bytes]) -> None:
        self._subscribers.discard(queue)
        if not self._subscribers and self._task is not None:
            self._task.cancel()
            self._task = None
            self.connected = False

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)

    def _deliver(self, message: bytes) -> None:
        for queue in self._subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(message)

    async def _run(self) -> None:
        retry_s = _FIRST_RETRY_S
        while self._subscribers:
            try:
                async with websockets.connect(self._url, max_size=None, open_timeout=3) as upstream:
                    self.connected = True
                    retry_s = _FIRST_RETRY_S
                    async for message in upstream:
                        if isinstance(message, bytes):
                            self._deliver(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Camera relay %s: %s", self._url, exc)
            self.connected = False
            await asyncio.sleep(retry_s)
            retry_s = min(retry_s * 2, _MAX_RETRY_S)

    async def close(self) -> None:
        self._subscribers.clear()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.connected = False


class RelayRegistry:
    """The relays in use, one per camera per vision service address."""

    def __init__(self) -> None:
        self._relays: dict[str, CameraRelay] = {}

    @property
    def subscribers(self) -> int:
        """Readers across every camera."""
        return sum(relay.subscribers for relay in list(self._relays.values()))

    def relay(self, service_url: str, camera_id: str) -> CameraRelay:
        url = camera_socket_url(service_url, camera_id)
        relay = self._relays.get(url)
        if relay is None:
            relay = self._relays[url] = CameraRelay(url)
        return relay

    async def close(self) -> None:
        relays, self._relays = list(self._relays.values()), {}
        for relay in relays:
            await relay.close()


def camera_socket_url(service_url: str, camera_id: str) -> str:
    """The vision service's WebSocket address for one camera."""
    parts = urlsplit(service_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return f"{scheme}://{parts.netloc}/cameras/{camera_id}/ws"


async def subscription(relay: CameraRelay) -> AsyncIterator[bytes]:
    """Frame messages from a relay until the caller stops iterating."""
    queue = relay.subscribe()
    try:
        while True:
            yield await queue.get()
    finally:
        relay.unsubscribe(queue)


async def _http_line(reader: asyncio.StreamReader, context: str) -> bytes:
    """Read one bounded framing line, refusing truncated or oversized input."""
    try:
        line = await reader.readuntil(b"\r\n")
    except asyncio.IncompleteReadError as exc:
        raise ConnectionError(f"Vision stream ended inside {context}") from exc
    except asyncio.LimitOverrunError as exc:
        raise ConnectionError(f"Vision stream {context} exceeds the framing limit") from exc
    if len(line) > _HTTP_LINE_LIMIT:
        raise ConnectionError(f"Vision stream {context} exceeds the framing limit")
    return line[:-2]


async def _http_headers(reader: asyncio.StreamReader) -> dict[str, list[str]]:
    status = (await _http_line(reader, "status line")).decode("latin-1")
    fields = status.split(" ", 2)
    if len(fields) < 2 or fields[0] not in {"HTTP/1.0", "HTTP/1.1"} or fields[1] != "200":
        raise ConnectionError(f"Vision service answered {status!r}")
    size = len(status) + 2
    headers: dict[str, list[str]] = {}
    while True:
        line = await _http_line(reader, "response headers")
        size += len(line) + 2
        if size > _HTTP_HEADERS_LIMIT:
            raise ConnectionError("Vision response headers exceed the framing limit")
        if not line:
            return headers
        name, separator, value = line.partition(b":")
        if not separator or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ConnectionError("Malformed vision response header")
        headers.setdefault(name.decode("ascii").lower(), []).append(value.decode("latin-1").strip())


async def _http_body(reader: asyncio.StreamReader, *, chunked: bool, length: int | None) -> AsyncIterator[bytes]:
    """Decode HTTP transfer framing while preserving multipart bytes exactly."""
    if chunked:
        while True:
            line = await _http_line(reader, "chunk size")
            size_text = line.partition(b";")[0]
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,16}", size_text):
                raise ConnectionError("Malformed vision stream chunk size")
            remaining = int(size_text, 16)
            if remaining == 0:
                trailer_size = 0
                while True:
                    trailer = await _http_line(reader, "chunk trailers")
                    trailer_size += len(trailer) + 2
                    if trailer_size > _HTTP_HEADERS_LIMIT:
                        raise ConnectionError("Vision stream trailers exceed the framing limit")
                    if not trailer:
                        return
                    if b":" not in trailer or trailer.startswith((b" ", b"\t")):
                        raise ConnectionError("Malformed vision stream trailer")
            while remaining:
                data = await reader.read(min(remaining, _HTTP_READ_SIZE))
                if not data:
                    raise ConnectionError("Vision stream ended inside a chunk")
                remaining -= len(data)
                yield data
            try:
                ending = await reader.readexactly(2)
            except asyncio.IncompleteReadError as exc:
                raise ConnectionError("Vision stream ended before a chunk terminator") from exc
            if ending != b"\r\n":
                raise ConnectionError("Malformed vision stream chunk terminator")
    else:
        remaining = length
        while remaining is None or remaining > 0:
            data = await reader.read(_HTTP_READ_SIZE if remaining is None else min(remaining, _HTTP_READ_SIZE))
            if not data:
                if remaining:
                    raise ConnectionError("Vision stream ended before its declared Content-Length")
                return
            if remaining is not None:
                remaining -= len(data)
            yield data


async def open_http_stream(url: str, timeout_s: float = 5.0) -> tuple[str, AsyncIterator[bytes]]:
    """Open a vision response and stream its decoded HTTP body.

    Multipart boundaries belong to the body; HTTP chunk sizes and trailers
    do not. A server may send chunked framing even for an HTTP/1.0 request.
    """
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        raise ConnectionError("Vision stream URL must use HTTP or HTTPS")
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path + ("?" + parts.query if parts.query else "")
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=parts.scheme == "https", limit=_HTTP_LINE_LIMIT), timeout_s,
    )
    try:
        writer.write((f"GET {path} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                      "Accept: */*\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n").encode("ascii"))
        await asyncio.wait_for(writer.drain(), timeout_s)
        headers = await asyncio.wait_for(_http_headers(reader), timeout_s)
        transfer = [token.strip().lower() for value in headers.get("transfer-encoding", []) for token in value.split(",")]
        if transfer and transfer != ["chunked"]:
            raise ConnectionError("Unsupported vision stream Transfer-Encoding")
        lengths = [value.strip() for entry in headers.get("content-length", []) for value in entry.split(",")]
        if transfer and lengths:
            raise ConnectionError("Ambiguous vision stream transfer framing")
        if lengths and (any(not re.fullmatch(r"[0-9]{1,20}", value) for value in lengths)
                        or len({int(value) for value in lengths}) != 1):
            raise ConnectionError("Invalid vision stream Content-Length")
        encoding = [value.strip().lower() for value in headers.get("content-encoding", [])]
        if encoding and encoding != ["identity"]:
            raise ConnectionError("Unsupported vision stream Content-Encoding")
        length = int(lengths[0]) if lengths else None
    except BaseException:
        writer.close()
        raise
    content_type = headers.get("content-type", ["application/octet-stream"])[-1]

    async def body() -> AsyncIterator[bytes]:
        try:
            async for data in _http_body(reader, chunked=bool(transfer), length=length):
                yield data
        finally:
            writer.close()

    return content_type, body()
