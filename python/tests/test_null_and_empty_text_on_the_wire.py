"""What the framed wires (UART and CAN) send for a null and for the empty text, and what each arrives as.

A null is the empty value: no bytes.  The empty text is not: the length-prefixed string form of "" is the one
byte 0, and a single byte is read as a number, so the empty text arrives on both ends of both wires as the number 0.
That is a limit of the wire form (MQTT keeps a null, "" and 0 apart); these tests pin it, and pin that a null is
never taken for it.  The board's side of the same bytes is checked in cyd/src/bus_null_selftest.cpp (env
native_bus_null): no bytes is a null, one byte 0 is the number 0.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _p in (_REPO / "python", _REPO / "services"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from composeio.transport_can import CANTransport  # noqa: E402
from composeio.transport_uart import decode_value, encode_value  # noqa: E402


def test_a_null_is_no_bytes_and_comes_back_a_null():
    assert encode_value(None) == b""
    assert decode_value(b"") is None


def test_the_empty_text_is_the_byte_zero_and_comes_back_the_number_zero():
    assert encode_value("") == b"\x00"
    got = decode_value(encode_value(""))
    assert got == 0 and not isinstance(got, str) and got is not None


def test_a_null_and_the_empty_text_stay_apart_on_the_wire():
    assert encode_value(None) != encode_value("")
    assert encode_value("") == encode_value(0)          # the limit: the empty text and the number 0 are the same bytes


def test_can_sends_the_same_bytes_as_uart():
    for v in (None, "", 0, "a"):
        assert CANTransport._encode_value(v) == encode_value(v)
    assert CANTransport._decode_value(b"") is None
    assert CANTransport._decode_value(b"\x00") == 0
