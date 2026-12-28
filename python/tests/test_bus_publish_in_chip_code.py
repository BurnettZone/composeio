"""The MQTT chip code's publish(), set_will() and connect_count(): the shape the host tests cannot reach.

bus_publish_core.h is run by the host tests (native_bus_build, and native_bus_build_tsan under the thread sanitizer);
bus_mqtt.cpp is compiled for the chip only.  These tests read the files as text for what ties the two together: the settings
that keep every existing build as it was, the one place the message is written, and the order of the steps that matters.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "cyd" / "src"
MQTT = (SRC / "bus_mqtt.cpp").read_text()
CORE = (SRC / "bus_publish_core.h").read_text()
SETTING = "#if CXC_BUS_PUBLISH_CAP > 0 || CXC_BUS_WILL_CAP > 0"


def _method(text: str, head: str) -> str:
    start = text.index(head)
    depth = 0
    for i in range(text.index("{", start), len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i + 1]
    raise AssertionError(head)


def test_both_settings_default_to_zero_and_no_build_sets_them():
    build = (SRC / "bus_mqtt_build.h").read_text()
    assert re.search(r"#define CXC_BUS_PUBLISH_CAP 0\b", build) and re.search(r"#define CXC_BUS_WILL_CAP 0\b", build)
    setters = [p for p in [REPO / "cyd" / "platformio.ini", REPO / "cyd" / "CMakeLists.txt", SRC / "CMakeLists.txt"]
               if "CXC_BUS_PUBLISH_CAP" in p.read_text() or "CXC_BUS_WILL_CAP" in p.read_text()]
    assert setters == []


def test_everything_new_in_the_mqtt_transport_is_behind_the_setting():
    depth = 0
    inside = []
    for line in MQTT.splitlines():
        stripped = line.strip()
        if stripped.startswith("#if"):
            depth += 1
            inside.append(stripped == SETTING or (inside and inside[-1]) or stripped == "#if CXC_BUS_WILL_CAP > 0")
        elif stripped.startswith("#endif"):
            depth -= 1
            inside.pop()
        elif re.search(r"\bs_pub\b|s_pub_lock|s_pub_port|BusPublishCore|EspPublishPort|say_publish_refused", line):
            assert inside and inside[-1], line
    assert depth == 0


def test_the_envelope_is_written_in_one_place():
    for p in SRC.glob("*"):
        if p.suffix in (".h", ".cpp") and "selftest" not in p.name and "fuzz" not in p.name:
            n = p.read_text().count('\\"scope\\":\\"global\\"')
            assert n == (1 if p.name == "bus_mqtt_json.h" else 0), p.name
    json_h = (SRC / "bus_mqtt_json.h").read_text()
    for fn in ("bus_mqtt_state_text", "bus_mqtt_state_number"):
        assert "bus_mqtt_envelope(" in _method(json_h, "inline int " + fn)
    assert "bus_mqtt_envelope(" in _method((SRC / "bus_mqtt_build.h").read_text(), "inline int bus_mqtt_publish_text")


def test_publish_asks_which_task_it_is_on_before_it_takes_the_lock():
    body = _method(CORE, "BusPublishResult publish(const BusPublish& m)")
    assert body.index("on_client_task()") < body.index("port_.lock()")
    assert "refuse_on_client_task()" in body


def test_the_sequence_number_is_taken_only_for_a_message_the_client_took():
    body = _method(CORE, "void publish_locked(")
    assert body.index("client_send(") < body.index("seq_commit()")
    assert body.index("build(") < body.index("port_.connected()") < body.index("client_send(")
    assert "ClientDeclined" in body and "NotConnected" in body and "Handed" in body


def test_a_will_is_a_retained_state_at_qos_1_and_is_built_when_it_is_set():
    body = _method(CORE, "bool set_will(")
    assert "BusMessageType::State" in body and "!m.retain" in body and "started_" in body
    view = _method(CORE, "struct BusWillView")
    assert "int qos = 1;" in view and "int retain = 1;" in view
    start = _method(MQTT, "static bool mqtt_init(")
    assert start.index("mark_started(") < start.index("last_will.topic")
    refusal = re.search(r"    if \(!s_pub\.mark_started\(s_client_id\)\) \{\n[^\n]*\n        return false;\n    \}\n", start)
    assert refusal is not None and refusal.start() < start.index("last_will.topic")


def test_the_chip_port_recognises_the_client_task_by_the_name_esp_mqtt_gives_it():
    port = _method(MQTT, "struct EspPublishPort")
    assert 'strcmp(pcTaskGetName(nullptr), "mqtt_task") == 0' in port
    assert "esp_mqtt_client_publish(s_client, topic, payload, 0, qos, retain)" in port


def test_the_connect_count_rises_once_for_each_connect_on_the_client_task():
    body = _method(MQTT, "static void mqtt_event(")
    connected = body[body.index("case MQTT_EVENT_CONNECTED:"):body.index("case MQTT_EVENT_DISCONNECTED:")]
    assert connected.index("s_connected = true;") < connected.index("s_pub.note_connected();")
    assert body.count("note_connected()") == 1


def test_the_uart_and_can_transports_keep_the_default_that_refuses():
    for name in ("bus_uart.cpp", "bus_can.cpp", "bus_transport_select.cpp"):
        text = (SRC / name).read_text()
        assert "BusSend publish(" not in text and "bool set_will(" not in text and "connect_count()" not in text, name
    seam = (SRC / "bus_transport.h").read_text()
    assert "virtual BusSend publish(const BusPublish&) { return BusSend::Refused; }" in seam
    assert "virtual bool set_will(const char* /*client_id*/, const BusPublish&) { return false; }" in seam
