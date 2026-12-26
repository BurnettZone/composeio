"""A text the MQTT reader refuses is not used by anyone (cyd/src/bus_head.h).

bus_head.h decides what a message does with its "src", "type" and "scope" texts, and the host test native_bus_head runs
it.  bus_mqtt.cpp is compiled for the chip only, so THESE TESTS READ IT AS TEXT (they do not run it): they check the
shape the host test cannot reach, that handle_data takes every decision about those three fields from the header, keeps
the order own-echo check, type, scope, name, counts a refusal once, and has no read whose answer is thrown away.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "cyd" / "src"
MQTT = (SRC / "bus_mqtt.cpp").read_text()
INI = (ROOT / "cyd" / "platformio.ini").read_text()


def _function(text: str, signature: str) -> str:
    start = text.index(signature)
    return text[start:text.index("\n}\n", start)]


HANDLE = _function(MQTT, "static void handle_data(")


def test_the_host_test_of_the_header_has_an_environment():
    assert "[env:native_bus_head]" in INI and "+<bus_head_selftest.cpp>" in INI


def test_handle_data_asks_the_header_for_src_type_and_scope():
    for call in ('bus_head_src(json_value(payload, "src")', 'bus_head_type(json_value(payload, "type")',
                 'bus_head_scope(json_value(payload, "scope")'):
        assert HANDLE.count(call) == 1, call
    assert '#include "bus_head.h"' in MQTT


def test_handle_data_keeps_no_copy_of_the_rule_and_ignores_no_answer():
    # no read of a field in handle_data except the value, whose answer is looked at
    assert "json_string(" not in HANDLE.replace("bus_json_string(", "")
    assert "bus_json_string(" not in HANDLE
    assert HANDLE.count("bus_json_read(") == 1 and "const BusJsonRead got = bus_json_read(val" in HANDLE
    assert "bus_message_type_from_name(" not in HANDLE
    # no call anywhere in the file whose answer is thrown away
    for line in MQTT.splitlines():
        assert not re.match(r"\s*(bus_)?json_(string|read)\(", line), line
    assert "static bool json_string(" not in MQTT


def test_the_order_is_own_echo_then_type_then_scope_then_name():
    order = [HANDLE.index(x) for x in ("bus_head_src(", "strcmp(src, s_client_id)", "bus_head_type(", "bus_head_scope(",
                                      "bus_ns_resolve(")]
    assert order == sorted(order)


def test_a_refusal_is_counted_once_and_a_type_nobody_knows_is_not_counted():
    assert HANDLE.count("note_head_refused(") == 3
    for field in ("src", "type", "scope"):
        assert re.search(rf"bus_head_{field}\(.*\n(.*\n)?\s*if \(head\.say == BusHeadSay::Refused\) "
                         r"\{ note_head_refused\(topic, topic_len, head\); return; \}", HANDLE), field
    assert re.search(r"BusHeadSay::Unknown\) return;", HANDLE)
    body = _function(MQTT, "static void note_head_refused(")
    assert body.count("s_refused.note(") == 1 and "s_refused.total" in body and "bus_topic_for_log(" in body
    assert "s_refused" not in HANDLE, "a refusal is counted in note_head_refused only, once"
    assert '"src"' in body and '"type"' in body and '"scope"' in body


def test_a_refused_src_is_dropped_but_a_src_too_long_to_be_this_board_is_not():
    assert "static_assert(sizeof(s_client_id) <= kBusHeadSrcCap" in HANDLE
    header = (SRC / "bus_head.h").read_text()
    body = _function(header, "inline BusHeadAnswer bus_head_src(")
    assert "BusJsonRead::TooLong)" in body.split("return bus_head_answer(BusHeadSay::Use")[0]
