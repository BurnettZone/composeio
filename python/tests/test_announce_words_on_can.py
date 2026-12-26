"""The build and health words of a device's announcement, as text and as a number: one reader, no guess.

A 32-bit word of the announcement goes as 8 hexadecimal digits of text on MQTT and UART, and as a tagged int32 on a
classic CAN frame, whose text room is 7 bytes (cyd/src/announce_pack.h).  A word with its top bit set is a negative
int32 on the wire.  What reads them is device_announce.decode_word (through DeviceReport.apply, which the fleet report
uses): a string is read as hex digits, an integer as the 32 bits of the word, a float is refused.  The wire and JSON
carry the type, so nothing guesses.  The host test native_announce_word checks that the firmware builds the same five
bytes as Python.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from composeio import device_announce as da
from composeio.transport_can import CANTransport, _reset_loopbacks_for_tests
from composeio.transport import BusMessage, MessageType
from composeio.transport_uart import decode_value, encode_value

REPO = Path(__file__).resolve().parents[2]


def _gen():
    spec = importlib.util.spec_from_file_location("gen_announce_word_header",
                                                  REPO / "python" / "scripts" / "gen_announce_word_header.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GEN = _gen()
WORDS = GEN.WORDS
TOP_BIT = [w for w in WORDS if w >= 1 << 31]
assert TOP_BIT and [w for w in WORDS if w < 1 << 31]


def _bridge():
    spec = importlib.util.spec_from_file_location("_cmb_announce_words",
                                                  REPO / "services" / "can_mqtt_bridge" / "bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("word", WORDS, ids=lambda w: "%08x" % w)
def test_the_five_bytes_a_can_board_sends_are_read_as_the_word(word):
    data = GEN.wire(word)
    assert len(data) == 5 and data[0] == 0xFE and len(data) <= 8        # a tagged int32 fits a classic CAN frame
    value = decode_value(data)
    assert isinstance(value, int) and value == GEN.signed(word)
    assert (value < 0) == (word >= 1 << 31)                             # the top bit is the sign
    assert da.decode_word(value, width=32) == word


@pytest.mark.parametrize("word", WORDS, ids=lambda w: "%08x" % w)
def test_the_text_form_from_mqtt_and_uart_is_read_as_the_same_word(word):
    text = "%08x" % word
    assert da.decode_word(text, width=32) == word                       # MQTT: a JSON string
    wire = encode_value(text)                                           # UART: a length-prefixed string, 9 bytes
    assert len(wire) == 9 and decode_value(wire) == text
    assert da.decode_word(decode_value(wire), width=32) == word
    assert da.decode_word(json.loads(json.dumps(text)), width=32) == word


@pytest.mark.parametrize("word", WORDS, ids=lambda w: "%08x" % w)
def test_both_forms_give_the_same_report(word):
    as_text, as_number = da.DeviceReport(device_id="a"), da.DeviceReport(device_id="b")
    for leaf in ("build", "health"):
        as_text.apply(leaf, "%08x" % word, 1.0)
        as_number.apply(leaf, GEN.signed(word), 1.0)
    assert as_text.build == as_number.build == word
    assert as_text.health == as_number.health == word
    assert as_text.health_decoded == as_number.health_decoded


def test_a_decimal_looking_text_is_hex_and_the_number_is_the_number():
    """The two forms of 0x12813962 differ in type, and only the type says which is which."""
    assert da.decode_word("12813962", width=32) == 0x12813962            # text: hex digits
    assert da.decode_word(12813962, width=32) == 12813962                # number: this very number
    assert da.decode_word(0x12813962, width=32) == 0x12813962


def test_a_negative_int32_is_the_word_with_its_top_bit_set():
    assert da.decode_word(-1, width=32) == 0xFFFFFFFF
    assert da.decode_word(-2147483648, width=32) == 0x80000000
    assert da.decode_word(-559038737, width=32) == 0xDEADBEEF
    assert da.decode_word(GEN.signed(0xDEADBEEF), width=32) == da.decode_word("deadbeef", width=32)


def test_a_float_is_still_refused_for_a_word():
    """A float32 cannot hold a CRC-32: a word that went through one is refused, from CAN as from anywhere."""
    float_frame = bytes((0xFF,)) + b"\x00\x00\x80\x4f"                    # a tagged float32
    value = decode_value(float_frame)
    assert isinstance(value, float)
    assert da.decode_word(value, width=32) is None


def test_a_health_word_with_its_top_bit_set_survives_the_can_form():
    packed = da.pack_health(free_heap_bytes=40000 * 1024, reset_reason=1, link_health=1, flags=0x0F)
    assert packed >= 1 << 31
    rep = da.DeviceReport(device_id="can-node")
    rep.apply("health", decode_value(GEN.wire(packed)), 1.0)
    assert rep.health == packed
    h = rep.health_decoded
    assert (h.heap_kb, h.reset_reason, h.link, h.flags) == (40000, 1, 1, 0x0F)


@pytest.mark.parametrize("word", [w for w in WORDS if w > 255 or w >= 1 << 31], ids=lambda w: "%08x" % w)
def test_through_a_real_can_bus_the_same_five_bytes_cross_and_are_read(word):
    """Two CAN nodes on a loopback bus: what the board sends for a word is what Python's own encoder writes for the
    signed number (5 bytes, for a word that needs them), and the receiver reads the word back."""
    assert encode_value(GEN.signed(word)) == GEN.wire(word)
    _reset_loopbacks_for_tests()
    tx = CANTransport(channel="loopback", node_id=4)
    rx = CANTransport(channel="loopback", node_id=9)
    tx.start()
    rx.start()
    got: list[BusMessage] = []
    ns = da.announce_namespace("can-node", "build")
    rx.subscribe(ns, got.append)
    try:
        tx.send(BusMessage(namespace=ns, type=MessageType.STATE, value=GEN.signed(word), scope="global"))
        assert len(got) == 1
        rep = da.DeviceReport(device_id="can-node")
        rep.apply("build", got[0].value, 1.0)
        assert rep.build == word
    finally:
        tx.stop()
        rx.stop()
        _reset_loopbacks_for_tests()


@pytest.mark.parametrize("word", WORDS, ids=lambda w: "%08x" % w)
def test_through_the_can_bridge_the_number_reaches_mqtt_as_a_number_and_reads_the_same(word):
    mod = _bridge()
    ns = da.announce_namespace("can-node", "build")
    mod.register_ns(ns)
    msg = BusMessage(namespace=ns, type=MessageType.STATE, value=0, source="probe", scope="global")
    decoded = mod.message_from_can(mod.can_id_from_message(msg), GEN.wire(word))
    assert decoded is not None and decoded.value == GEN.signed(word)
    on_mqtt = json.loads(json.dumps(decoded.to_json()))
    assert isinstance(on_mqtt["val"], int) and not isinstance(on_mqtt["val"], bool)
    rep = da.DeviceReport(device_id="can-node")
    rep.apply("build", BusMessage.from_json(on_mqtt).value, 1.0)
    assert rep.build == word
