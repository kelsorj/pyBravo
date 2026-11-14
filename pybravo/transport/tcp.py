"""TCP/IP transport for the Bravo (both Agile/Rabbit and Darwin controllers)."""

from __future__ import annotations

import logging
import select
import socket
import time

from pybravo.logging_config import TRACE
from pybravo.transport.adapters import bind_to_adapter, candidate_adapters, remember_adapter
from pybravo.transport.base import Transport

logger = logging.getLogger(__name__)

DEFAULT_PORT = 10000  # typical Bravo TCP port

# When the connect timeout is shared between several adapters, no single
# attempt gets less than this. An instrument on a local link answers in
# milliseconds; this leaves room for one retransmitted SYN.
_MIN_ATTEMPT_TIMEOUT_S = 2.0


def _create_socket() -> socket.socket:
    return socket.socket(socket.AF_INET, socket.SOCK_STREAM)


class TCPTransport(Transport):
    """TCP/IP socket connection to the Bravo controller."""

    def __init__(self, address: str, port: int = DEFAULT_PORT, connect_timeout: float = 5.0):
        self._address = address
        self._port = port
        self._connect_timeout = connect_timeout
        self._socket: socket.socket | None = None

    def connect(self) -> None:
        if self._socket:
            return
        logger.info("Connecting via TCP: %s:%d", self._address, self._port)
        adapters = candidate_adapters(self._address, self._port)
        if len(adapters) < 2:
            # The usual case: at most one adapter is on the instrument's
            # subnet, so the operating system's route is unambiguous.
            self._socket = self._open(None, self._connect_timeout)
        else:
            self._socket = self._open_through_one_of(adapters)
        logger.info("TCP connection established: %s:%d", self._address, self._port)

    def _open_through_one_of(self, adapters: list[dict]) -> socket.socket:
        """Connect when several adapters share the instrument's subnet.

        The operating system cannot tell which of them the instrument is on,
        so each is tried in turn with the socket bound to it. The connect
        timeout is shared between the attempts rather than multiplied.
        """
        attempt_timeout = max(self._connect_timeout / len(adapters), _MIN_ATTEMPT_TIMEOUT_S)
        last_error: OSError | None = None
        for adapter in adapters:
            try:
                sock = self._open(adapter, attempt_timeout)
            except OSError as exc:
                last_error = exc
                logger.warning(
                    "No TCP connection to %s:%d through adapter %s (%s): %s",
                    self._address, self._port, adapter.get("name"), adapter["ip"], exc,
                )
                continue
            remember_adapter(self._address, adapter["ip"])
            logger.info(
                "Reached %s:%d through adapter %s (%s)",
                self._address, self._port, adapter.get("name"), adapter["ip"],
            )
            return sock
        assert last_error is not None
        raise last_error

    def _open(self, adapter: dict | None, timeout: float) -> socket.socket:
        sock = _create_socket()
        try:
            sock.settimeout(timeout)
            if adapter is not None:
                bind_to_adapter(sock, adapter)
            sock.connect((self._address, self._port))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # Sends use the socket's own timeout, so restore the configured
            # one after a shortened per-adapter attempt.
            sock.settimeout(self._connect_timeout)
        except BaseException:
            sock.close()
            raise
        return sock

    def disconnect(self) -> None:
        if self._socket:
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._socket.close()
            logger.info("TCP connection closed: %s:%d", self._address, self._port)
        self._socket = None

    def send(self, data: bytes) -> None:
        if not self._socket:
            raise ConnectionError("TCP transport is not connected")
        if logger.isEnabledFor(TRACE):
            logger.log(TRACE, "TCP TX %d bytes: %s", len(data), data.hex())
        self._socket.sendall(data)

    def receive(self, timeout_ms: int = 2000) -> bytes:
        if not self._socket:
            raise ConnectionError("TCP transport is not connected")
        self._socket.settimeout(timeout_ms / 1000.0)
        try:
            data = self._socket.recv(4096)
        except socket.timeout as exc:
            raise TimeoutError(
                f"No response within {timeout_ms}ms from {self._address}:{self._port}"
            ) from exc
        if not data:
            raise ConnectionError("Connection closed by remote host")
        return data

    def receive_exact(self, num_bytes: int, timeout_ms: int = 2000) -> bytes:
        if not self._socket:
            raise ConnectionError("TCP transport is not connected")
        deadline = time.monotonic() + timeout_ms / 1000.0
        buf = bytearray()
        while len(buf) < num_bytes:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise TimeoutError(
                    f"Timed out reading {num_bytes} bytes from "
                    f"{self._address}:{self._port} (got {len(buf)})"
                )
            self._socket.settimeout(remaining_time)
            try:
                chunk = self._socket.recv(num_bytes - len(buf))
            except socket.timeout as exc:
                raise TimeoutError(
                    f"Timed out reading {num_bytes} bytes from "
                    f"{self._address}:{self._port} (got {len(buf)})"
                ) from exc
            if not chunk:
                raise ConnectionError("Connection closed by remote host")
            buf.extend(chunk)
        result = bytes(buf)
        if logger.isEnabledFor(TRACE):
            logger.log(TRACE, "TCP RX %d bytes: %s", len(result), result.hex())
        return result

    def drain_pending(self) -> int:
        """Read and discard any bytes already in the receive buffer.

        Uses select() to check for pending data without changing the
        socket's blocking mode (avoids WinError 10035 races).
        Returns the number of bytes drained (0 if buffer was clean).
        """
        if not self._socket:
            return 0
        drained = 0
        while True:
            readable, _, _ = select.select([self._socket], [], [], 0)
            if not readable:
                break
            try:
                chunk = self._socket.recv(4096)
                if not chunk:
                    break
                drained += len(chunk)
            except OSError:
                break
        if drained:
            logger.warning("Drained %d stale bytes from TCP buffer", drained)
        return drained

    @property
    def is_connected(self) -> bool:
        return self._socket is not None

    def reconnect(self) -> None:
        """Disconnect and reconnect (used by Darwin controller on timeout)."""
        self.disconnect()
        self.connect()
