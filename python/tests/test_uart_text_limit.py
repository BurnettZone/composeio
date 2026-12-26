"""A text longer than a UART board holds is refused by the board, whole; the sender is told at the source.

The board (cyd/src/bus_frame.cpp, bus_value_decode) does not cut a string that does not fit its event: it refuses
it, counts it, and keeps the value it had. These tests pin the Python half of that rule:

  * the limit the Python side knows (UART_TEXT_LIMIT) is the one the firmware default gives (event size 96, a
    terminator, so 95 text bytes), read out of cyd/src/bus_transport.h so that the two cannot drift;
  * the wire form of a text at the limit and one byte over it (the length byte says exactly what the board sees);
  * the bridge says, once for each namespace, that a text will be refused, and counts every one.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
for _p in (_REPO / "python", _REPO / "services"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from composeio.transport import BusMessage, MessageType  # noqa: E402
from composeio.transport_uart import (  # noqa: E402
    UART_TEXT_LIMIT, decode_value, encode_value, text_over_limit,
)
from uart_mqtt_bridge.bridge import UartMqttBridge  # noqa: E402


def _firmware_default_text_cap() -> int:
    """The default event text size of every board but qualia_display, as bus_transport.h defines it."""
    src = (_REPO / "cyd" / "src" / "bus_transport.h").read_text()
    m = re.search(r"#else\s*#define CXC_BUS_STR_CAP_DEFAULT (\d+)", src)
    assert m, "bus_transport.h no longer defines CXC_BUS_STR_CAP_DEFAULT in an #else branch"
    return int(m.group(1))


def test_the_limit_is_the_firmware_default_less_the_terminator():
    assert UART_TEXT_LIMIT == _firmware_default_text_cap() - 1 == 95


@pytest.mark.parametrize("text, over", [
    ("a" * 94, False),
    ("a" * 95, False),
    ("a" * 96, True),
    ("a" * 93 + "\u00e9", False),        # 93 + a 2-byte character = 95 bytes: fits
    ("a" * 94 + "\u00e9", True),         # 96 bytes: the character is over the edge, so the whole text is
    ("\u00e9" * 48, True),               # 48 characters but 96 bytes: bytes count, not characters
    ("\u00e9" * 47, False),              # 94 bytes
    ("", False),
])
def test_text_over_limit_counts_utf8_bytes(text, over):
    assert text_over_limit(text) is over


@pytest.mark.parametrize("value", [0, 1, 253, 70000, 1.5, True, None, b"x" * 200, 10 ** 120])
def test_only_text_counts(value):
    assert text_over_limit(value) is False


def test_a_limit_can_be_given():
    assert text_over_limit("a" * 40, 39) is True
    assert text_over_limit("a" * 39, 39) is False


@pytest.mark.parametrize("n", [94, 95, 96, 150, 200])
def test_the_wire_form_carries_the_whole_text_and_its_length(n):
    """What the board decodes: [len][text]; len is what it compares with the room. Up to 200 bytes it is whole."""
    wire = encode_value("a" * n)
    assert wire[0] == n and len(wire) == n + 1
    assert decode_value(wire) == "a" * n


def _bridge() -> UartMqttBridge:
    b = UartMqttBridge.__new__(UartMqttBridge)      # no port and no broker: only the counters are under test
    b.too_long = 0
    b._warned_long = set()
    return b


def _msg(ns: str, value) -> BusMessage:
    return BusMessage(namespace=ns, type=MessageType.STATE, value=value, source="test")


def test_bridge_says_once_per_namespace_and_counts_all(caplog):
    b = _bridge()
    with caplog.at_level(logging.WARNING, logger="uart_mqtt_bridge"):
        for _ in range(3):
            b._note_long_text(_msg("chat/line", "x" * 96))
        b._note_long_text(_msg("chat/other", "y" * 120))
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2 and "chat/line" in lines[0] and "chat/other" in lines[1]
    assert "96 bytes" in lines[0] and "95" in lines[0]
    assert b.too_long == 4


def test_bridge_is_quiet_for_a_text_that_fits_and_for_numbers(caplog):
    b = _bridge()
    with caplog.at_level(logging.WARNING, logger="uart_mqtt_bridge"):
        b._note_long_text(_msg("a/b", "x" * 95))
        b._note_long_text(_msg("a/b", 42))
        b._note_long_text(_msg("a/b", 1.5))
    assert not caplog.records and b.too_long == 0


def test_bridge_limit_follows_its_setting(caplog):
    b = _bridge()
    b.text_limit = 200
    with caplog.at_level(logging.WARNING, logger="uart_mqtt_bridge"):
        b._note_long_text(_msg("a/b", "x" * 150))
    assert not caplog.records and b.too_long == 0
