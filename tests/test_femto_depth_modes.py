"""Pin the mode contract shared by capture, conversion, and preview."""

from dataclasses import FrozenInstanceError

import pytest

from experimental.femto_macos.depth_modes import get_mode


@pytest.mark.parametrize(("name", "engine", "size", "transport", "raw_bytes", "transport_bytes", "output_bytes"), [
    ("nfov", 4, (640, 576), (7680, 434), 6635520, 6666240, 1474560),
    ("wfov-binned", 7, (512, 512), (8192, 290), 4718592, 4751360, 1048576),
])
def test_mode_contract_distinguishes_raw_transport_from_depth_pixels(name, engine, size, transport,
                                                                  raw_bytes, transport_bytes, output_bytes):
    mode = get_mode(name)
    assert mode.engine_mode == engine
    assert (mode.width, mode.height) == size
    assert (mode.transport_width, mode.transport_height) == transport
    assert mode.raw_bytes == raw_bytes
    assert mode.transport_bytes == transport_bytes
    assert mode.output_bytes == output_bytes
    assert mode.captures == 9
    assert mode.transport_bytes >= mode.raw_bytes + 320
    with pytest.raises(FrozenInstanceError):
        mode.engine_mode = 99


@pytest.mark.parametrize("name", [None, "", "wide", "wfov", "7", 7, [], {}, "WFOV-BINNED"])
def test_mode_is_explicit_and_unknown_or_ambiguous_names_are_rejected(name):
    with pytest.raises(ValueError, match="Depth mode"):
        get_mode(name)
