"""Pass camera video from the vision service to browsers through this server.

Browsers talk to one origin, so a page opened on another machine works and
nothing extra has to be reachable. For each camera there is one connection to
the vision service however many people are watching, and it exists only while
somebody is.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import websockets

logger = logging.getLogger(__name__)

_FIRST_RETRY_S = 0.5
_MAX_RETRY_S = 5.0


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


async def open_http_stream(url: str, timeout_s: float = 5.0) -> tuple[str, AsyncIterator[bytes]]:
    """Open an endless HTTP response and return its content type and body.

    Used for the vision service's own multipart streams. The request is made
    as HTTP/1.0 so the body arrives as plain bytes until the connection
    closes, with no chunk framing to undo.
    """
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path + ("?" + parts.query if parts.query else "")
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
    try:
        writer.write(f"GET {path} HTTP/1.0\r\nHost: {parts.netloc}\r\nAccept: */*\r\n\r\n".encode("ascii"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout_s)
    except BaseException:
        writer.close()
        raise
    lines = head.decode("latin-1").split("\r\n")
    status = lines[0].split(" ", 2)
    if len(status) < 2 or status[1] != "200":
        writer.close()
        raise ConnectionError(f"Vision service answered {lines[0]!r}")
    content_type = "application/octet-stream"
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-type":
            content_type = value.strip()

    async def body() -> AsyncIterator[bytes]:
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    return
                yield chunk
        finally:
            writer.close()

    return content_type, body()
