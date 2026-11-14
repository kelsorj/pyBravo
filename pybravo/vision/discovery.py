"""Find network cameras and ask one what it is.

Uses only the standard library. The wire format is the contract in
``docs/camera-firmware.md``: a camera answers an ASCII probe on UDP port 7651
with the same JSON document it serves at ``/info``.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import select
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from urllib.parse import urlsplit

from pybravo.transport.adapters import enumerate_ipv4_adapters

logger = logging.getLogger(__name__)

DISCOVERY_PORT = 7651
DISCOVERY_PROBE = b"pybravo-camera-discover/1"
SERVICE_NAME = "pybravo-camera"

_DEFAULT_STREAM_PORT = 81
_DEFAULT_STREAM_PATH = "/stream"
_DEFAULT_CAPTURE_PATH = "/capture"


def camera_urls(info: dict, host: str) -> dict[str, str]:
    """The addresses to read a camera at, from its ``/info`` and the host it answered on."""
    http_port = int(info.get("http_port") or 80)
    stream_port = int(info.get("stream_port") or _DEFAULT_STREAM_PORT)
    base = f"http://{host}" if http_port == 80 else f"http://{host}:{http_port}"
    return {
        "base_url": base,
        "stream_url": f"http://{host}:{stream_port}{info.get('stream_path') or _DEFAULT_STREAM_PATH}",
        "capture_url": base + (info.get("capture_path") or _DEFAULT_CAPTURE_PATH),
    }


def parse_discovery_reply(payload: bytes, sender_ip: str) -> dict | None:
    """A camera record from one discovery datagram, or ``None`` if it is not one.

    The sender's address is trusted over any ``ip`` the camera reports about
    itself: it is the address that demonstrably reaches the camera.
    """
    try:
        info = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("service") != SERVICE_NAME:
        return None
    camera_id = info.get("id")
    if not isinstance(camera_id, str) or not camera_id:
        return None
    record = dict(info)
    record["ip"] = sender_ip
    record.update(camera_urls(info, sender_ip))
    return record


def _broadcast_address(ip: str, netmask: str) -> str | None:
    try:
        return str(ipaddress.IPv4Network(f"{ip}/{netmask}", strict=False).broadcast_address)
    except ValueError:
        return None


def discover_cameras(
    timeout_s: float = 1.0,
    *,
    adapters: list[dict] | None = None,
    port: int = DISCOVERY_PORT,
    targets: Iterable[tuple[str, int]] = (),
) -> list[dict]:
    """Cameras that answer a discovery probe within ``timeout_s``.

    One probe goes to the broadcast address of every local adapter, sent from
    a socket bound to that adapter so a host with several adapters on one
    subnet reaches each of them. ``targets`` adds directed probes to specific
    ``(host, port)`` pairs. Each camera appears once, with ``adapter_ip`` set
    to the local address its reply arrived on when that is known.
    """
    sockets: list[tuple[socket.socket, str | None]] = []
    try:
        for adapter in enumerate_ipv4_adapters() if adapters is None else adapters:
            ip = str(adapter.get("ip") or "")
            broadcast = _broadcast_address(ip, str(adapter.get("netmask") or ""))
            if not ip or ip.startswith("127.") or not broadcast:
                continue
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((ip, 0))
                sock.sendto(DISCOVERY_PROBE, (broadcast, port))
            except OSError as exc:
                logger.debug("Camera discovery could not probe from adapter %s: %s", ip, exc)
                sock.close()
                continue
            sockets.append((sock, ip))

        directed = list(targets)
        if directed:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sent = False
            for host, target_port in directed:
                try:
                    sock.sendto(DISCOVERY_PROBE, (host, target_port))
                    sent = True
                except OSError as exc:
                    logger.debug("Camera discovery could not probe %s:%s: %s", host, target_port, exc)
            if sent:
                sockets.append((sock, None))
            else:
                sock.close()

        found: dict[str, dict] = {}
        deadline = time.monotonic() + timeout_s
        by_socket = dict(sockets)
        while sockets:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            readable, _, _ = select.select([sock for sock, _ in sockets], [], [], remaining)
            for sock in readable:
                try:
                    payload, (sender_ip, _sender_port) = sock.recvfrom(2048)
                except OSError:
                    continue
                record = parse_discovery_reply(payload, sender_ip)
                if record is None:
                    continue
                record["adapter_ip"] = by_socket.get(sock)
                found.setdefault(record["id"], record)
        return sorted(found.values(), key=lambda item: str(item.get("name") or item["id"]))
    finally:
        for sock, _ in sockets:
            sock.close()


def probe_camera(base_url: str, timeout_s: float = 3.0) -> dict:
    """What the camera at ``base_url`` is, from its ``/info``.

    A camera that has no ``/info`` is an older one that offers only the stream
    and single captures; it is reported with ``api`` 1 and the conventional
    addresses. Raises ``OSError`` when nothing answers at all.
    """
    base = base_url.rstrip("/")
    if "//" not in base:
        base = "http://" + base
    host = urlsplit(base).hostname or ""
    try:
        with urllib.request.urlopen(base + "/info", timeout=timeout_s) as response:
            body = response.read(8192)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        record: dict = {"service": SERVICE_NAME, "api": 1, "ip": host}
        record.update(camera_urls({}, host))
        record["base_url"] = base
        record["capture_url"] = base + _DEFAULT_CAPTURE_PATH
        return record
    try:
        info = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OSError(f"{base}/info did not return JSON") from exc
    if not isinstance(info, dict) or info.get("service") != SERVICE_NAME:
        raise OSError(f"{base}/info is not a pyBravo camera")
    record = dict(info)
    record["ip"] = host
    record.update(camera_urls(info, host))
    record["base_url"] = base
    record["capture_url"] = base + (info.get("capture_path") or _DEFAULT_CAPTURE_PATH)
    return record
