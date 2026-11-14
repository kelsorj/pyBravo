"""Camera video for browsers, on its own thread and port.

The main server's event loop also carries instrument status reads, and a read
from a connected, idle instrument can hold that loop for a few hundred
milliseconds at a time. Video relayed through it arrives in bursts and loses
about half its frames. This server runs its own event loop on its own thread,
so nothing the main server is busy with can hold up a frame, and nothing here
can hold up the main server.

It does one thing: a WebSocket at ``/vision/<camera id>`` that sends the same
frame messages as the main server's ``/ws/vision/<camera id>``. It accepts
nothing from the viewer and changes nothing. The main server's route stays as
the fallback for a page that cannot reach this port.
"""

from __future__ import annotations

import asyncio
import http
import logging
import re
import threading
from collections.abc import Callable
from urllib.parse import urlsplit

from pybravo.web.vision_relay import RelayRegistry

try:
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed
except ImportError:  # an old websockets package: pages use the main server's socket
    serve = None
    ConnectionClosed = Exception

logger = logging.getLogger(__name__)

VIDEO_PATH = "/vision/{camera_id}"
_PATH = re.compile(r"/vision/([a-z0-9][a-z0-9_-]{0,31})")


def camera_id_from_path(path: str) -> str | None:
    """The camera a request path names, or None if it is not a video path."""
    match = _PATH.fullmatch(path.split("?", 1)[0])
    return match.group(1) if match else None


def origin_allowed(origin: str | None, host: str | None) -> bool:
    """Whether a page from ``origin`` may watch.

    A browser lets any web page open a WebSocket to any address, so without
    this check a page from an unrelated site, open in the same browser, could
    watch the cameras. Pages served from the machine the request was sent to
    may watch; a client that sends no origin is not a browser page.
    """
    if not origin:
        return True
    try:
        origin_host = urlsplit(origin).hostname
        request_host = urlsplit("//" + host).hostname if host else None
    except ValueError:
        return False
    return bool(origin_host) and origin_host == request_host


class VideoServer:
    """Relays camera frames to browsers from a thread of its own."""

    def __init__(self, *, enabled: Callable[[], bool], service_url: Callable[[], str]) -> None:
        self._enabled = enabled
        self._service_url = service_url
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._relays: RelayRegistry | None = None
        self._ready = threading.Event()
        self._port: int | None = None

    @property
    def port(self) -> int | None:
        """The port being listened on, or None when not running."""
        return self._port

    @property
    def viewers(self) -> int:
        relays = self._relays
        return relays.subscribers if relays is not None else 0

    def start(self, host: str, port: int, timeout_s: float = 5.0) -> bool:
        """Start listening. Returns False, with the reason logged, if it cannot."""
        if self._thread is not None:
            return self._port is not None
        if serve is None:
            logger.warning("Camera video port unavailable: the installed websockets package is too old")
            return False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, args=(host, port), name="camera-video", daemon=True)
        self._thread.start()
        self._ready.wait(timeout_s)
        if self._port is None:
            self.stop()
            return False
        logger.info("Camera video on port %d", self._port)
        return True

    def stop(self, timeout_s: float = 5.0) -> None:
        thread, self._thread = self._thread, None
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass  # the loop closed between the check and the call
        if thread is not None:
            thread.join(timeout_s)

    def _run(self, host: str, port: int) -> None:
        try:
            asyncio.run(self._serve(host, port))
        except OSError as exc:
            logger.warning("Camera video port %d unavailable: %s", port, exc)
        except Exception:
            logger.exception("Camera video server stopped")
        finally:
            self._port = None
            self._loop = None
            self._stop = None
            self._ready.set()

    async def _serve(self, host: str, port: int) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._relays = RelayRegistry()
        try:
            # Viewers send nothing, so incoming messages are kept tiny. JPEG
            # does not compress further, so compression is off.
            async with serve(self._handle, host, port, process_request=self._check_request,
                             compression=None, max_size=1024) as server:
                self._port = server.sockets[0].getsockname()[1]
                self._ready.set()
                await self._stop.wait()
        finally:
            relays, self._relays = self._relays, None
            await relays.close()

    def _check_request(self, connection, request):
        """Refuse a request before it becomes a WebSocket; None lets it through."""
        if not origin_allowed(request.headers.get("Origin"), request.headers.get("Host")):
            return connection.respond(http.HTTPStatus.FORBIDDEN, "This page may not watch the cameras\n")
        if camera_id_from_path(request.path) is None:
            return connection.respond(http.HTTPStatus.NOT_FOUND, "Not a camera video address\n")
        try:
            enabled = bool(self._enabled())
        except Exception:
            enabled = False
        if not enabled:
            return connection.respond(http.HTTPStatus.NOT_FOUND, "Vision feature is disabled in the active profile\n")
        return None

    async def _handle(self, connection) -> None:
        camera_id = camera_id_from_path(connection.request.path)
        relays = self._relays
        if camera_id is None or relays is None:
            return
        try:
            relay = relays.relay(self._service_url(), camera_id)
        except Exception as exc:
            logger.debug("Camera video for %s: no vision service address: %s", camera_id, exc)
            await connection.close(1011, "Vision service address unavailable")
            return
        queue = relay.subscribe()
        sender = asyncio.ensure_future(_send_frames(connection, queue))
        try:
            # Reading is how a viewer leaving is noticed, even while the
            # camera is idle and nothing is being sent.
            async for _ in connection:
                pass
        except ConnectionClosed:
            pass
        finally:
            relay.unsubscribe(queue)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)


async def _send_frames(connection, queue: asyncio.Queue[bytes]) -> None:
    try:
        while True:
            await connection.send(await queue.get())
    except ConnectionClosed:
        pass
