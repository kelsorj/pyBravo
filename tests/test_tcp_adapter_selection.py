"""TCP connect when more than one local adapter is on the instrument's subnet."""

import logging
import socket
import threading

import pytest

from pybravo.transport import adapters as adapters_module
from pybravo.transport import tcp as tcp_module
from pybravo.transport.tcp import TCPTransport

LAN = {"name": "lan0", "ip": "192.168.0.158", "netmask": "255.255.255.0"}
DIRECT = {"name": "usb0", "ip": "192.168.0.2", "netmask": "255.255.255.0"}
OTHER = {"name": "vpn0", "ip": "10.8.0.4", "netmask": "255.255.0.0"}
INSTRUMENT = "192.168.0.51"


class FakeSocket:
    """Records what the transport does; reachable only from ``reachable_from``."""

    def __init__(self, reachable_from, log):
        self._reachable_from = reachable_from
        self.bound_ip = None
        self.timeouts = []
        self.closed = False
        log.append(self)

    def settimeout(self, value):
        self.timeouts.append(value)

    def bind(self, address):
        self.bound_ip = address[0]

    def setsockopt(self, *args):
        pass

    def connect(self, address):
        if self.bound_ip not in self._reachable_from:
            raise socket.timeout("timed out")

    def close(self):
        self.closed = True


@pytest.fixture
def sockets(monkeypatch):
    """Route socket creation through fakes; returns (created, set_reachable)."""
    created = []
    reachable = {"from": {None}}
    monkeypatch.setattr(tcp_module, "_create_socket", lambda: FakeSocket(reachable["from"], created))
    monkeypatch.setattr(adapters_module, "_remembered", {})
    return created, lambda *ips: reachable.update({"from": set(ips)})


def _candidates(monkeypatch, *found):
    monkeypatch.setattr(tcp_module, "candidate_adapters", lambda address, port: list(found))


def test_adapters_on_subnet_keeps_only_on_link_adapters_once_each():
    listed = [LAN, DIRECT, OTHER, dict(DIRECT), {"name": "lo0", "ip": "127.0.0.1", "netmask": "255.0.0.0"}]
    assert adapters_module.adapters_on_subnet(INSTRUMENT, listed) == [LAN, DIRECT]
    assert adapters_module.adapters_on_subnet("10.8.3.3", listed) == [OTHER]
    assert adapters_module.adapters_on_subnet("172.16.0.9", listed) == []


@pytest.mark.parametrize("address", ["bravo.local", "", "127.0.0.1", "192.168.0"])
def test_adapters_on_subnet_ignores_names_loopback_and_malformed_addresses(address):
    assert adapters_module.adapters_on_subnet(address, [LAN, DIRECT]) == []


def test_candidates_put_the_remembered_adapter_before_the_system_default(monkeypatch):
    monkeypatch.setattr(adapters_module, "enumerate_ipv4_adapters", lambda: [LAN, DIRECT, OTHER])
    monkeypatch.setattr(adapters_module, "default_source_ip", lambda address, port: LAN["ip"])
    monkeypatch.setattr(adapters_module, "_remembered", {})

    assert adapters_module.candidate_adapters(INSTRUMENT, 7613) == [LAN, DIRECT]
    adapters_module.remember_adapter(INSTRUMENT, DIRECT["ip"])
    assert adapters_module.candidate_adapters(INSTRUMENT, 7613) == [DIRECT, LAN]
    # A remembered adapter for another instrument does not reorder this one.
    assert adapters_module.candidate_adapters("192.168.0.60", 7613) == [LAN, DIRECT]


def test_candidates_are_empty_rather_than_an_error_when_adapters_cannot_be_listed(monkeypatch):
    def broken():
        raise RuntimeError("no interface listing")

    monkeypatch.setattr(adapters_module, "enumerate_ipv4_adapters", broken)
    assert adapters_module.candidate_adapters(INSTRUMENT, 7613) == []


@pytest.mark.parametrize("found", [(), (DIRECT,)])
def test_unambiguous_route_connects_the_ordinary_way(monkeypatch, sockets, found):
    created, _ = sockets
    _candidates(monkeypatch, *found)

    transport = TCPTransport(INSTRUMENT, 7613, connect_timeout=5.0)
    transport.connect()

    assert transport.is_connected
    assert len(created) == 1
    assert created[0].bound_ip is None
    assert created[0].timeouts == [5.0, 5.0]


def test_falls_back_to_the_adapter_that_reaches_the_instrument(monkeypatch, sockets, caplog):
    created, reachable_from = sockets
    reachable_from(DIRECT["ip"])
    _candidates(monkeypatch, LAN, DIRECT)

    transport = TCPTransport(INSTRUMENT, 7613, connect_timeout=5.0)
    with caplog.at_level(logging.WARNING, logger="pybravo.transport.tcp"):
        transport.connect()

    assert transport.is_connected
    assert [sock.bound_ip for sock in created] == [LAN["ip"], DIRECT["ip"]]
    assert created[0].closed and not created[1].closed
    # The 5 s budget is shared, and the working socket gets the full timeout back.
    assert created[0].timeouts == [2.5]
    assert created[1].timeouts == [2.5, 5.0]
    assert "through adapter lan0" in caplog.text
    assert adapters_module.remembered_adapter(INSTRUMENT) == DIRECT["ip"]


def test_each_attempt_keeps_a_minimum_timeout(monkeypatch, sockets):
    created, reachable_from = sockets
    reachable_from(DIRECT["ip"])
    _candidates(monkeypatch, LAN, DIRECT)

    TCPTransport(INSTRUMENT, 7613, connect_timeout=1.0).connect()

    assert created[0].timeouts == [2.0]


def test_raises_the_last_error_and_leaves_nothing_open_when_no_adapter_reaches_it(monkeypatch, sockets):
    created, reachable_from = sockets
    reachable_from()
    _candidates(monkeypatch, LAN, DIRECT)

    transport = TCPTransport(INSTRUMENT, 7613, connect_timeout=5.0)
    with pytest.raises(socket.timeout):
        transport.connect()

    assert not transport.is_connected
    assert [sock.bound_ip for sock in created] == [LAN["ip"], DIRECT["ip"]]
    assert all(sock.closed for sock in created)
    assert adapters_module.remembered_adapter(INSTRUMENT) is None


def test_failed_ordinary_connect_closes_its_socket(monkeypatch, sockets):
    created, reachable_from = sockets
    reachable_from()
    _candidates(monkeypatch)

    with pytest.raises(socket.timeout):
        TCPTransport(INSTRUMENT, 7613).connect()

    assert created[0].closed


def test_real_socket_round_trip_on_loopback():
    """The unbound path still works against a real listener."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def echo():
        conn, _ = server.accept()
        with conn:
            conn.sendall(conn.recv(16))

    worker = threading.Thread(target=echo, daemon=True)
    worker.start()
    transport = TCPTransport("127.0.0.1", port, connect_timeout=2.0)
    try:
        transport.connect()
        transport.send(b"ping")
        assert transport.receive_exact(4, timeout_ms=2000) == b"ping"
    finally:
        transport.disconnect()
        server.close()
        worker.join(timeout=2)
