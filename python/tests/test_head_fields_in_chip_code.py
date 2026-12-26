"""A text the MQTT reader refuses is not used by anyone (cyd/src/bus_mqtt_read.h and bus_head.h).

bus_mqtt_read (bus_mqtt_read.h) turns one incoming message into the event the board stores, in one step: it calls
bus_head_decide (bus_head.h: "src", "type", "scope"), then reads the name, then the value; it decides what is dropped and
counts a refused message once.  The host tests native_bus_head and native_bus_read run that step against a real
BusTextRefusals: the order, the count (once per refused message, never otherwise), the log rule, the room of every text.
bus_mqtt.cpp is compiled for the chip only, so THESE TESTS READ IT AS TEXT (they do not run it).  They hold only what no
host test can: that the chip code gives the step the board's own state, that its one decision (a drop returns) is not
weakened, that nothing beside the step counts a refusal, and that no reader's answer is thrown away.  A reshaping of the
code that keeps those does not turn them red.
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


def test_the_host_tests_of_the_step_have_environments():
    assert "[env:native_bus_head]" in INI and "+<bus_head_selftest.cpp>" in INI
    assert "[env:native_bus_read]" in INI and "+<bus_mqtt_read_selftest.cpp>" in INI


def test_handle_data_gives_the_step_the_boards_own_id_name_counter_and_clock():
    # these four live only in the chip code: the host test passes its own
    assert HANDLE.count("bus_mqtt_read(") == 1
    call = HANDLE[HANDLE.index("const BusHeadIn in"):HANDLE.index("bus_mqtt_read(")]
    assert "s_client_id" in call and "bus_binding_confirm_namespace()" in call
    assert re.search(r"bus_mqtt_read\(in, s_refused, esp_timer_get_time\(\), ev, r\);", HANDLE)
    assert "static_assert(sizeof(s_client_id) <= kBusHeadSrcCap" in HANDLE


def test_a_drop_returns_always():
    # the one decision handle_data keeps: whatever the step dropped (a refused text, an own echo, a type nobody knows,
    # a missing value, ...) is not handed on.  Pinned as one unconditional `return` under the answer's `go` alone.
    lines = [ln.strip() for ln in HANDLE.splitlines()]
    said = [i for i, ln in enumerate(lines) if ln.startswith("say_refused(")]
    assert len(said) == 1 and lines[said[0]] == "say_refused(topic, topic_len, ev.ns, sizeof(ev.str) - 1, r);"
    assert lines[said[0] + 1] == "if (r.go == BusHeadGo::Drop) return;"
    assert re.findall(r"\br\.\w+", HANDLE) == ["r.go"]       # nothing else of the answer is looked at here
    assert HANDLE.count("BusHeadGo::") == 1


def test_nothing_beside_the_step_counts_a_refusal_and_the_lines_only_say_it():
    # the line is written only when the step says it is due, and writing it counts nothing
    for fn in ("say_refused", "say_head_refused", "say_name_refused", "say_text_unreadable", "say_text_refused"):
        body = _function(MQTT, f"static void {fn}(")
        assert "s_refused.note(" not in body, fn
    assert _function(MQTT, "static void say_refused(").lstrip().splitlines()[1].strip() == "if (!r.log_due) return;"
    assert "s_refused" not in HANDLE.replace("bus_mqtt_read(in, s_refused, esp_timer_get_time()", "")


def test_no_answer_of_the_reader_is_thrown_away():
    assert "bus_json_" not in HANDLE and "json_string(" not in HANDLE      # every read is in the step
    for line in MQTT.splitlines():
        assert not re.match(r"\s*(bus_)?json_(string|read)\(", line), line
    read = (SRC / "bus_mqtt_read.h").read_text()
    assert "const BusJsonRead got = bus_json_read(val, ev.str, sizeof(ev.str));" in read
