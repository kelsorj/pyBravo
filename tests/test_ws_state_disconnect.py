"""The state socket lets go of a page that has left, whether or not an instrument is connected."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from pybravo.web import server


class Page:
    """A browser page on the state socket that leaves after a moment."""

    def __init__(self, leaves_after_s=0.05, send_fails_after=None):
        self.sent = []
        self._leaves_after_s = leaves_after_s
        self._send_fails_after = send_fails_after

    async def accept(self):
        pass

    async def send_json(self, state):
        if self._send_fails_after is not None and len(self.sent) >= self._send_fails_after:
            raise WebSocketDisconnect(1001)
        self.sent.append(state)

    async def send_text(self, text):
        pass

    async def receive(self):
        await asyncio.sleep(self._leaves_after_s)
        return {"type": "websocket.disconnect", "code": 1001}


def _bravo(connected):
    profile = SimpleNamespace(connection=SimpleNamespace(controller_type="simulation"))
    return SimpleNamespace(is_connected=connected, profile=profile, get_state=lambda: {"connected": connected})


@pytest.fixture(autouse=True)
def _no_other_pages(monkeypatch):
    monkeypatch.setattr(server.ws_manager, "active_connections", [])


async def test_a_page_that_leaves_while_no_instrument_is_connected_is_let_go(monkeypatch):
    """Nothing is sent while disconnected, so this used to loop until the server was killed."""
    monkeypatch.setattr(server, "get_bravo", lambda: _bravo(connected=False))
    page = Page()
    await asyncio.wait_for(server.websocket_state(page), 2)
    assert page.sent == [] and server.ws_manager.active_connections == []


async def test_a_connected_page_gets_state_until_it_leaves(monkeypatch):
    monkeypatch.setattr(server, "get_bravo", lambda: _bravo(connected=True))
    page = Page(leaves_after_s=0.2)
    await asyncio.wait_for(server.websocket_state(page), 2)
    assert len(page.sent) >= 2 and page.sent[0] == {"connected": True}
    assert server.ws_manager.active_connections == []


async def test_a_send_to_a_page_that_has_gone_ends_the_loop_and_forgets_the_page(monkeypatch):
    monkeypatch.setattr(server, "get_bravo", lambda: _bravo(connected=True))
    page = Page(leaves_after_s=30, send_fails_after=1)
    await asyncio.wait_for(server.websocket_state(page), 2)
    assert len(page.sent) == 1 and server.ws_manager.active_connections == []
