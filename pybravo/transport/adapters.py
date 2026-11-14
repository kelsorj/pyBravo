"""Local IPv4 network adapters, and which of them can reach an instrument.

A host can have two adapters on the same subnet, for example a site LAN and a
second adapter cabled straight to the instrument. The operating system then
has two equally specific routes to the instrument's address and picks one
without knowing where the instrument is. An ordinary connection can leave by
the wrong adapter and time out, even though discovery, which probes each
adapter separately, still finds the instrument.

``candidate_adapters`` lists the adapters that have an address on-link so a
transport can bind its socket to each in turn instead of relying on that
choice.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import subprocess
import sys
import threading

logger = logging.getLogger(__name__)

# Instrument address -> IP of the local adapter that last reached it. Only an
# ordering hint: a remembered adapter that stops working costs one attempt.
_remembered: dict[str, str] = {}
_remembered_lock = threading.Lock()


def enumerate_ipv4_adapters() -> list[dict]:
    """Enumerate network interfaces with IPv4 addresses and netmasks.

    Uses ``ipconfig`` on Windows, ``ifconfig`` on macOS/Linux.
    Falls back to ``socket.getaddrinfo`` if both fail.
    """
    adapters: list[dict] = []

    if os.name == "nt":
        # Windows: parse ipconfig output
        try:
            result = subprocess.run(
                ["ipconfig"], capture_output=True, text=True, timeout=5,
            )
            current_iface: str | None = None
            current_ip: str | None = None
            current_mask: str | None = None
            for line in result.stdout.split("\n"):
                stripped = line.strip()
                # New adapter section (not indented, ends with colon)
                if line and not line[0].isspace() and ":" in line:
                    if current_iface and current_ip and current_mask:
                        adapters.append({
                            "name": current_iface,
                            "ip": current_ip,
                            "netmask": current_mask,
                        })
                    current_iface = line.split(":")[0].strip()
                    current_ip = None
                    current_mask = None
                m = re.search(r"IPv4 Address[^:]*:\s*(\d+\.\d+\.\d+\.\d+)", stripped)
                if m:
                    ip = m.group(1)
                    if not ip.startswith("127."):
                        current_ip = ip
                m = re.search(r"Subnet Mask[^:]*:\s*(\d+\.\d+\.\d+\.\d+)", stripped)
                if m:
                    current_mask = m.group(1)
            if current_iface and current_ip and current_mask:
                adapters.append({
                    "name": current_iface,
                    "ip": current_ip,
                    "netmask": current_mask,
                })
        except Exception:
            pass
    else:
        # macOS/Linux: parse ifconfig output
        try:
            result = subprocess.run(
                ["ifconfig"], capture_output=True, text=True, timeout=5,
            )
            current_iface = None
            for line in result.stdout.split("\n"):
                m = re.match(r"^(\w+):", line)
                if m:
                    current_iface = m.group(1)
                m = re.match(
                    r"\s+inet\s+(\d+\.\d+\.\d+\.\d+)"
                    r"\s+netmask\s+(0x[0-9a-fA-F]+|\d+\.\d+\.\d+\.\d+)",
                    line,
                )
                if m and current_iface:
                    ip = m.group(1)
                    if ip.startswith("127."):
                        continue
                    netmask_raw = m.group(2)
                    if netmask_raw.startswith("0x"):
                        nm = int(netmask_raw, 16)
                        netmask = (
                            f"{(nm >> 24) & 0xFF}."
                            f"{(nm >> 16) & 0xFF}."
                            f"{(nm >> 8) & 0xFF}."
                            f"{nm & 0xFF}"
                        )
                    else:
                        netmask = netmask_raw
                    adapters.append({"name": current_iface, "ip": ip, "netmask": netmask})
        except Exception:
            pass

    # Fallback: socket.getaddrinfo
    if not adapters:
        try:
            hostname = socket.gethostname()
            all_ips = socket.getaddrinfo(hostname, None, socket.AF_INET)
            seen: set[str] = set()
            for info in all_ips:
                ip = info[4][0]
                if ip not in seen and not ip.startswith("127."):
                    seen.add(ip)
                    adapters.append({"name": hostname, "ip": ip, "netmask": "255.255.255.0"})
        except Exception:
            pass

    if not adapters:
        adapters.append({"name": "localhost", "ip": "127.0.0.1", "netmask": "255.255.255.0"})

    return adapters


def remember_adapter(address: str, local_ip: str) -> None:
    """Record that the adapter holding ``local_ip`` reached ``address``."""
    with _remembered_lock:
        _remembered[address] = local_ip


def remembered_adapter(address: str) -> str | None:
    with _remembered_lock:
        return _remembered.get(address)


def adapters_on_subnet(address: str, adapters: list[dict] | None = None) -> list[dict]:
    """Adapters whose own subnet contains ``address``, one per local IP.

    Returns nothing for a host name, a loopback target or a malformed
    address: binding is only meaningful for a literal on-link IPv4 address.
    """
    try:
        target = ipaddress.IPv4Address(address)
    except ValueError:
        return []
    if target.is_loopback:
        return []
    found: list[dict] = []
    seen: set[str] = set()
    for adapter in enumerate_ipv4_adapters() if adapters is None else adapters:
        ip = str(adapter.get("ip") or "")
        if not ip or ip in seen or ip.startswith("127."):
            continue
        try:
            network = ipaddress.IPv4Network(f"{ip}/{adapter.get('netmask')}", strict=False)
        except ValueError:
            continue
        if network.prefixlen < 32 and target in network:
            seen.add(ip)
            found.append(adapter)
    return found


def default_source_ip(address: str, port: int) -> str | None:
    """The local IP the operating system would use to reach ``address``.

    Connecting a UDP socket selects a route without sending anything.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((address, port))
        return probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()


def candidate_adapters(address: str, port: int) -> list[dict]:
    """On-link adapters for ``address``, most likely to reach it first.

    The adapter remembered for this address comes first, then the one the
    operating system would choose by itself, then any others. Never raises:
    a host whose adapters cannot be listed gets an empty list, which callers
    treat as "connect the ordinary way".
    """
    try:
        adapters = adapters_on_subnet(address)
        if len(adapters) < 2:
            return adapters
        remembered = remembered_adapter(address)
        default = default_source_ip(address, port)

        def rank(adapter: dict) -> int:
            if adapter["ip"] == remembered:
                return 0
            if adapter["ip"] == default:
                return 1
            return 2

        return sorted(adapters, key=rank)
    except Exception as exc:
        logger.debug("Could not list local adapters for %s: %s", address, exc)
        return []


def bind_to_adapter(sock: socket.socket, adapter: dict) -> None:
    """Make ``sock`` leave through ``adapter``.

    Binding the source address is enough on Windows. macOS and Linux can
    still route by destination alone, so the socket is also tied to the
    interface where the platform allows it. That second step is best-effort:
    it needs an interface name the platform recognises, and on older Linux
    kernels it needs privileges.
    """
    sock.bind((adapter["ip"], 0))
    name = str(adapter.get("name") or "")
    if not name:
        return
    try:
        if sys.platform == "darwin":
            sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), socket.if_nametoindex(name))
        elif sys.platform.startswith("linux"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, name.encode() + b"\0")
    except OSError as exc:
        logger.debug("Could not tie the socket to interface %s: %s", name, exc)
