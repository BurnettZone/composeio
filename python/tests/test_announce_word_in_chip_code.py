"""The announcement sends a 32-bit word in the form the transport can carry (cyd/src/announce.cpp).

announce_pack.h (the form, the int32 of a word) and bus_frame.cpp (the five bytes) are run by native_announce_word.
announce.cpp and the transports are compiled for the chip only, so these tests read them as text for what the host
cannot run: the build and health words go through the one function that asks the transport for its text room, a
classic CAN frame says 7, and nothing else about the announcement changes.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "cyd" / "src"
ANNOUNCE = (SRC / "announce.cpp").read_text()


def _function(text: str, signature: str) -> str:
    start = text.index(signature)
    return text[start:text.index("\n}\n", start)]


def test_the_word_is_sent_in_the_form_the_transport_can_carry():
    body = _function(ANNOUNCE, "static void publish_u32(")
    assert "ann_word_form(bus.text_room()) == AnnWordForm::Int32" in body
    assert "bus_value_encode_i32(ann_word_as_int32(v), w)" in body
    assert "bus.publish_raw(ns, BusMessageType::State, w, n)" in body
    assert "ann_hex32(v, hex)" in body and "bus.publish_state(ns, hex)" in body
    assert body.index("AnnWordForm::Int32") < body.index("ann_hex32(")


def test_the_buffer_of_the_number_is_the_named_width():
    body = _function(ANNOUNCE, "static void publish_u32(")
    assert "uint8_t w[kBusValueMaxNumeric];" in body       # a literal 4 or 5 here is the stack overwrite bus_frame.h warns of


def test_the_build_and_health_words_go_through_it_and_the_rest_do_not_change():
    full = _function(ANNOUNCE, "static void publish_full(")
    assert re.search(r"publish_u32\(bus, s_ns_build, s_build_fingerprint\);", full)
    assert re.search(r"publish_u32\(bus, s_ns_health, health\);", full)
    assert re.search(r"publish_u16\(bus, s_ns_scene, s_scene_hash\);", full)
    assert "publish_number(s_ns_transport, (double)tr)" in full
    assert "publish_u16" in ANNOUNCE and "ann_hex16(v, hex)" in _function(ANNOUNCE, "static void publish_u16(")


def test_a_classic_can_frame_says_seven_and_uart_says_two_hundred():
    can = (SRC / "bus_can.cpp").read_text()
    uart = (SRC / "bus_uart.cpp").read_text()
    assert "size_t text_room() const override { return bus_value_text_room(TWAI_FRAME_MAX_DLC); }" in can
    assert "size_t text_room() const override { return bus_value_text_room(1 + kBusFrameMaxString); }" in uart
    iface = (SRC / "bus_transport.h").read_text()
    assert "virtual size_t text_room() const { return (size_t)-1; }" in iface
    assert "text_room" not in (SRC / "bus_mqtt.cpp").read_text()       # MQTT has no frame: the default (unlimited)


def test_the_publish_raw_path_of_can_carries_a_five_byte_state():
    can = (SRC / "bus_can.cpp").read_text()
    body = _function(can, "    bool publish_raw(")
    assert "return send(ns, type, value, len);" in body
