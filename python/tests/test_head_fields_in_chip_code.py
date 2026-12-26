"""A text the MQTT reader refuses is not used by anyone (cyd/src/bus_head.h).

bus_head.h decides and counts what an incoming message does with its "src", "type" and "scope" texts, in one step
(bus_head_decide), and the host test native_bus_head runs that step against a real BusTextRefusals: the order, the count
(once per refused message, never otherwise), the log rule, the room of every text.  bus_mqtt.cpp is compiled for the
chip only, so THESE TESTS READ IT AS TEXT (they do not run it).  They hold only what no host test can: that the chip
code gives the step the board's own state, that nothing beside the step counts a head refusal, and that no reader's
answer is thrown away.  A reshaping of the code that keeps those does not turn them red.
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


def test_the_host_test_of_the_step_has_an_environment():
    assert "[env:native_bus_head]" in INI and "+<bus_head_selftest.cpp>" in INI


def test_handle_data_gives_the_step_the_boards_own_id_name_counter_and_clock():
    # these four live only in the chip code: the host test passes its own
    assert HANDLE.count("bus_head_decide(") == 1
    call = HANDLE[HANDLE.index("const BusHeadIn in"):HANDLE.index("bus_head_decide(")]
    assert "s_client_id" in call and "bus_binding_confirm_namespace()" in call
    assert re.search(r"bus_head_decide\(in, s_refused, esp_timer_get_time\(\), \w+\);", HANDLE)
    assert "static_assert(sizeof(s_client_id) <= kBusHeadSrcCap" in HANDLE
    assert "static_assert(sizeof(MqttEvent::scope) == kBusHeadScopeCap" in HANDLE


def test_nothing_beside_the_step_counts_a_head_refusal():
    # the line is written only when the step says so, and writing it counts nothing
    body = _function(MQTT, "static void say_head_refused(")
    assert "s_refused.note(" not in body and "s_refused.total" in body
    guarded = [ln for ln in HANDLE.splitlines() if "say_head_refused(" in ln]
    assert len(guarded) == 1 and "log_due" in guarded[0], "the line is written only when the step says it is due"
    assert "s_refused" not in HANDLE.replace("bus_head_decide(in, s_refused, esp_timer_get_time()", "")


def test_no_answer_of_the_reader_is_thrown_away():
    assert "json_string(" not in HANDLE.replace("bus_json_string(", "") and "bus_json_string(" not in HANDLE
    for line in MQTT.splitlines():
        assert not re.match(r"\s*(bus_)?json_(string|read)\(", line), line
    assert "const BusJsonRead got = bus_json_read(val" in HANDLE
