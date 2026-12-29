"""The relay bank's shell asks every speed whether it is the broker's stored copy.

relay_actuator.cpp decides what a speed does, given where it came from (ArrivalOrigin); the host tests run that
decision and the byte-level reader of the RETAIN bit (mqtt_publish_mark.h).  The shell is compiled for the chip only
(controller_main.cpp, retain_tap_client.h), so THESE TESTS READ IT AS TEXT.  They hold only what no host test can: that
the MQTT library reads its socket through the tap, that the tap feeds every byte the library reads and forgets a
half-read packet when the link is stopped or opened again, and that the speed reaches the actuator through the form
that takes the mark.  A reshaping of the code that keeps those does not turn them red.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "firmware" / "reactive_core" / "src"
MAIN = (SRC / "controller_main.cpp").read_text()
TAP = (SRC / "retain_tap_client.h").read_text()


def _body(text: str, signature: str) -> str:
    start = text.index(signature)
    return text[start:text.index("\n    }\n", start)]


def test_the_library_reads_its_socket_through_the_tap():
    assert re.search(r"RetainTapClient\s+tapClient\(\s*espClient\s*\)", MAIN)
    assert re.search(r"PubSubClient\s+mqtt\(\s*tapClient\s*\)", MAIN)


def test_a_speed_reaches_the_actuator_with_its_mark():
    branch = _body(MAIN, "if (g_relay.present() && strcmp(ns, g_relay.ns()) == 0) {")
    assert "tapClient.origin(strlen(topic), length)" in branch
    assert "g_relay.on_arrival(val, millis(), origin)" in branch
    # the form without a mark takes every speed as live; nothing in the shell may call it
    assert "g_relay.on_value(" not in MAIN


def test_the_tap_is_turned_on_where_a_relay_bank_is_configured():
    block = _body(MAIN, "if (g_cfg.relay.present) {")
    assert "tapClient.watch(true)" in block
    assert "void watch(bool on)" in TAP
    # a tap that is not watching answers Unknown, never Live
    assert "return _watch ? _m.origin(topic_len, payload_len) : ArrivalOrigin::Unknown;" in TAP


def test_every_byte_the_library_reads_is_seen_by_the_tap():
    single = _body(TAP, "int read() override {")
    bulk = _body(TAP, "int read(uint8_t* buf, size_t n) override {")
    assert "_watch && b >= 0) _m.feed((uint8_t)b)" in single
    assert "_watch && got > 0) _m.feed(buf, (size_t)got)" in bulk


def test_a_stopped_or_reopened_link_forgets_a_half_read_packet():
    for sig in ("int connect(IPAddress ip, uint16_t port) override",
                "int connect(const char* host, uint16_t port) override",
                "void stop() override"):
        line = TAP[TAP.index(sig):].splitlines()[0]
        assert "_m.reset()" in line, sig


def test_the_tap_changes_nothing_it_forwards():
    for call in ("_c.write(b)", "_c.write(buf, n)", "_c.available()", "_c.peek()", "_c.flush()",
                 "_c.connected()", "_c.stop()", "_c.connect(ip, port)", "_c.connect(host, port)"):
        assert call in TAP, call
