"""A text longer than the room of a frame is refused by the sender, never cut.

The rule from end to end: the receiving side (the board) drops a text that does not fit its event, counts it and says
so (test_uart_text_limit.py, cyd/src/bus_null_selftest.cpp); the sending side does not send such a text, tells its
caller and counts it. These tests pin the Python senders:

  * encode_value: 200 bytes go out whole, 201 raise TextTooLong; bytes are counted, not characters, so a two-byte or
    three-byte character at the edge counts whole; the empty text is the single byte 0; bytes (config chunks) have
    their own limits and are not text;
  * the room is the one the firmware names (kBusFrameMaxString in cyd/src/bus_frame.h), read from the header so the
    two cannot drift; the same edge cases are in the parity corpus (python/scripts/gen_uart_frame_corpus_header.py);
  * the UART and CAN transports do not raise for such a text, send nothing, count it, and say so once and then at
    most once in 10 seconds with the total; the next message goes out as usual;
  * the UART bridge does not say the same thing a second time for a text the transport refuses.
"""
from __future__ import annotations

import logging
import re
import sys
import uuid
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
for _p in (_REPO / "python", _REPO / "services"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from composeio.transport import BusMessage, MessageType  # noqa: E402
from composeio.transport_can import CANTransport, loopback_bus  # noqa: E402
from composeio.transport_uart import (  # noqa: E402
    WIRE_TEXT_ROOM, TextRefusals, TextTooLong, UARTTransport, decode_value, encode_message, encode_value,
)
from uart_mqtt_bridge.bridge import UartMqttBridge  # noqa: E402

ROOM = WIRE_TEXT_ROOM


def _msg(value, ns: str = "test/text_room") -> BusMessage:
    return BusMessage(namespace=ns, type=MessageType.STATE, value=value, source="test", scope="global")


def test_the_room_is_the_one_the_firmware_names():
    src = (_REPO / "cyd" / "src" / "bus_frame.h").read_text()
    m = re.search(r"kBusFrameMaxString\s*=\s*(\d+);", src)
    assert m and int(m.group(1)) == ROOM == 200


@pytest.mark.parametrize("text", [
    "a" * ROOM,                              # exactly the room
    "\u00e9" * (ROOM // 2),                  # 100 two-byte characters: 200 bytes
    "a" * (ROOM - 2) + "\u00e9",             # a two-byte character ends exactly at the room
    "\u20ac" * 66 + "ab",                    # 66 three-byte characters and two more bytes: 200
])
def test_a_text_up_to_the_room_goes_out_whole(text):
    assert len(text.encode("utf-8")) <= ROOM
    wire = encode_value(text)
    assert wire[0] == len(text.encode("utf-8")) and wire[1:] == text.encode("utf-8")
    assert decode_value(wire) == text


@pytest.mark.parametrize("text, size", [
    ("a" * (ROOM + 1), ROOM + 1),            # one byte over
    ("\u00e9" * (ROOM // 2) + "a", ROOM + 1),
    ("a" * (ROOM - 1) + "\u00e9", ROOM + 1),  # the character starts inside the room and ends over it: all of it goes
    ("\u20ac" * 67, 201),                    # 67 three-byte characters
    ("x" * 5000, 5000),
])
def test_a_text_over_the_room_is_refused_not_cut(text, size):
    with pytest.raises(TextTooLong) as e:
        encode_value(text)
    assert e.value.size == size and e.value.room == ROOM
    assert isinstance(e.value, ValueError)
    assert str(size) in str(e.value) and str(ROOM) in str(e.value)


def test_the_text_of_any_other_value_counts_too():
    with pytest.raises(TextTooLong):
        encode_value(["x"] * 300)            # str() of a long list is a long text


def test_the_empty_text_and_short_texts_are_unchanged():
    assert encode_value("") == b"\x00"       # read back as the number 0: a known limit of the wire form
    assert encode_value("on") == b"\x02on"
    assert encode_value(None) == b""


def test_bytes_are_not_text_and_keep_their_own_form():
    assert encode_value(b"z" * 250) == b"z" * 250            # config chunks go verbatim, whatever their length


def test_encode_message_raises_for_a_long_text_and_not_for_the_edge():
    with pytest.raises(TextTooLong):
        encode_message(_msg("a" * (ROOM + 1)))
    assert len(encode_message(_msg("a" * ROOM))) == 2 + 3 + 1 + ROOM + 1     # sync, len, hash(2)+type, len byte, text, crc


# ---- the count, and when to say so ---------------------------------------------------------------------------

def test_refusals_say_the_first_then_one_in_ten_seconds():
    now = [100.0]
    r = TextRefusals(clock=lambda: now[0])
    assert r.note() is True and r.total == 1                   # the first is said
    for _ in range(50):
        now[0] += 0.1
        assert r.note() is False                               # then silence, but every one is counted
    assert r.total == 51
    now[0] = 100.0 + 9.99
    assert r.note() is False
    now[0] = 100.0 + 10.0
    assert r.note() is True and r.total == 53                  # ten seconds after the last line: said, with the total
    now[0] += 5
    assert r.note() is False


def test_the_first_refusal_is_said_even_at_time_zero():
    r = TextRefusals(clock=lambda: 0.0)
    assert r.note() is True and r.note() is False


# ---- UART transport -------------------------------------------------------------------------------------------

class _Serial:
    def __init__(self):
        self.writes: list[bytes] = []

    def write(self, data: bytes):
        self.writes.append(bytes(data))


def _uart() -> tuple[UARTTransport, _Serial]:
    t = UARTTransport(port="/dev/null-not-opened")
    t._serial = _Serial()
    t._connected = True
    return t, t._serial


def test_uart_sends_nothing_for_a_long_text_and_does_not_raise(caplog):
    t, ser = _uart()
    with caplog.at_level(logging.WARNING, logger="composeio.transport.uart"):
        t.send(_msg("a" * (ROOM + 1)))
    assert ser.writes == []
    assert t.refused_texts.total == 1
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1 and "test/text_room" in lines[0] and "201" in lines[0] and "not sent" in lines[0]


def test_uart_sends_the_text_at_the_room_whole():
    t, ser = _uart()
    t.send(_msg("a" * ROOM))
    assert len(ser.writes) == 1 and t.refused_texts.total == 0


def test_a_state_refused_every_time_costs_one_line_and_the_next_message_goes_out(caplog):
    t, ser = _uart()
    with caplog.at_level(logging.WARNING, logger="composeio.transport.uart"):
        for _ in range(200):
            t.send(_msg("b" * 300))
        t.send(_msg("ok"))
    assert t.refused_texts.total == 200
    assert len([r for r in caplog.records]) == 1
    assert len(ser.writes) == 1 and decode_value(ser.writes[0][5:-1]) == "ok"


def test_a_refusal_does_not_touch_a_disconnected_transport():
    t, ser = _uart()
    t._connected = False
    t.send(_msg("a" * 999))
    assert ser.writes == [] and t.refused_texts.total == 0     # not connected: nothing is encoded, nothing counted


# ---- CAN transport --------------------------------------------------------------------------------------------

def _can():
    chan = "text-room-" + uuid.uuid4().hex
    return CANTransport(channel=chan, backend="loopback", node_id=3), chan


def test_can_refuses_a_text_over_the_room_and_says_so_once(caplog):
    t, chan = _can()
    with caplog.at_level(logging.WARNING, logger="composeio.transport_can"):
        for _ in range(20):
            t.send(_msg("c" * (ROOM + 1)))
    assert list(loopback_bus(chan).sent) == []
    assert t.oversize_refused == 20 and t.refused_texts.total == 20
    assert len(caplog.records) == 1 and "201" in caplog.records[0].getMessage()


def test_can_sends_a_short_text_and_refuses_one_over_seven_bytes():
    t, chan = _can()
    t.send(_msg("1234567"))
    assert len(loopback_bus(chan).sent) == 1 and t.oversize_refused == 0
    t.send(_msg("12345678"))                                    # 9 bytes encoded: the existing refusal, unchanged
    assert len(loopback_bus(chan).sent) == 1 and t.oversize_refused == 1 and t.refused_texts.total == 0


def test_can_size_of_a_text_with_no_wire_form_is_over_the_frame_and_does_not_raise():
    t, _ = _can()
    assert t.encoded_size(_msg("a" * 300)) == 301
    assert t.encoded_size(_msg("on")) == 3


# ---- the UART bridge does not say it twice ---------------------------------------------------------------------

def _bridge() -> UartMqttBridge:
    b = UartMqttBridge.__new__(UartMqttBridge)
    b.too_long = 0
    b._warned_long = set()
    return b


def test_the_bridge_leaves_a_text_over_the_room_to_the_transport(caplog):
    b = _bridge()
    with caplog.at_level(logging.WARNING, logger="uart_mqtt_bridge"):
        b._note_long_text(_msg("x" * (ROOM + 1)))
        b._note_long_text(_msg("x" * 5000))
    assert not caplog.records and b.too_long == 0


def test_the_bridge_still_says_it_for_a_text_the_board_will_refuse(caplog):
    b = _bridge()
    with caplog.at_level(logging.WARNING, logger="uart_mqtt_bridge"):
        b._note_long_text(_msg("x" * ROOM))                     # sent whole, the board refuses it
    assert len(caplog.records) == 1 and b.too_long == 1


def test_one_refused_text_does_not_stop_the_relay(caplog):
    """The bridge's relay down: the refused text is not sent, no exception reaches the callback, the next goes out."""
    b = _bridge()
    b.namespaces = ["test/text_room"]
    b.down = 0
    b.uart, ser = _uart()
    with caplog.at_level(logging.WARNING):
        b._on_mqtt(_msg("a" * 400))
        b._on_mqtt(_msg("ok"))
    assert len(ser.writes) == 1 and b.uart.refused_texts.total == 1
    assert not [r for r in caplog.records if r.exc_info], "no traceback: a refusal is not an exception in the relay"
    assert b.too_long == 0
