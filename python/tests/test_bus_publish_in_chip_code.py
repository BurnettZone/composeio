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
    up = _method(MQTT, "static bool mqtt_client_up(")
    assert "last_will.topic = w.topic;" in up
    assert up.index("last_will.topic") < up.index("esp_mqtt_client_init(&cfg)")


def test_the_chips_will_is_retained_and_at_qos_1():
    """The fields of the client's configuration are what the broker sees: a will with retain 0 is the feature broken."""
    up = _method(MQTT, "static bool mqtt_client_up(")
    fields = dict(re.findall(r"cfg\.session\.last_will\.(\w+) = ([^;]+);", up))
    assert fields == {"topic": "w.topic", "msg": "w.msg", "msg_len": "w.msg_len", "qos": "w.qos", "retain": "w.retain"}
    assert "const BusWillView w = s_pub.will();" in up and "if (w.topic) {" in up
    # the view's values come from one place, and the host test holds them (native_bus_build: the_will, publish_with_only_the_will_setting)
    assert "v.topic = will_topic_; v.msg = will_msg_; v.msg_len = will_len_;" in _method(CORE, "BusWillView will() const")


def test_the_core_is_started_only_when_the_client_really_started():
    init = _method(MQTT, "static bool mqtt_init(")
    assert "s_pub.start_client(s_client_id, mqtt_client_up)" in init
    assert re.search(r"    if \(!s_pub\.may_start\(s_client_id\)\) \{\n[^\n]*\n        return false;\n    \}\n", init)
    assert init.index("may_start(") < init.index("start_client(")
    assert "mark_started" not in MQTT and "mark_started" not in CORE
    up = _method(MQTT, "static bool mqtt_client_up(")
    started = up[up.index("esp_mqtt_client_start(s_client) != ESP_OK"):]
    assert started.index("esp_mqtt_client_destroy(s_client);") < started.index("s_client = nullptr;") < started.index("return false;")
    assert "started_ = true;" not in _method(CORE, "bool may_start(") and CORE.index("bring_up()") < CORE.index("started_ = true;")


def test_the_client_buffer_is_one_number_for_the_board_and_for_the_will():
    up = _method(MQTT, "static bool mqtt_client_up(")
    assert "cfg.buffer.size = (int)kBusMqttBuffer;" in up
    assert "buffer.out_size" not in MQTT          # esp-mqtt builds the CONNECT in out_size when it is set (esp_mqtt_set_config in mqtt_client.c)
    assert "bool set_will_whole(" in CORE and "bus_mqtt_connect_size(" in _method(CORE, "bool set_will_whole(")
    assert "kClientBuf = kBusMqttBuffer" in CORE
    assert 'username' not in MQTT and "credentials.authentication" not in MQTT   # a login comes from the address, and the port measures it
    assert "bus_mqtt_uri_login(bus_binding_active_mqtt(), user, pass)" in _method(MQTT, "struct EspPublishPort")


def test_the_clients_buffer_is_the_size_the_board_had_before_the_will_was_added():
    """kBusMqttBuffer replaced three literals of bus_mqtt.cpp; its values are those (1024, 4096 on the Qualia board, a build's own setting)."""
    build = (SRC / "bus_mqtt_build.h").read_text()
    chain = build[build.index("#ifdef QUALIA_DISPLAY\nstatic constexpr size_t kBusMqttBuffer"):]
    chain = chain[:chain.index("#endif") + 6]
    assert re.findall(r"(#ifdef QUALIA_DISPLAY|#elif defined\(CXC_BUS_MQTT_BUFFER\)|#else)\nstatic constexpr size_t kBusMqttBuffer = ([^;]+);", chain) == [
        ("#ifdef QUALIA_DISPLAY", "4096"), ("#elif defined(CXC_BUS_MQTT_BUFFER)", "CXC_BUS_MQTT_BUFFER"), ("#else", "1024")]


def test_the_refusal_counter_is_changed_under_its_own_guard_and_the_chip_has_one_before_start():
    port = _method(MQTT, "struct EspPublishPort")
    assert "portENTER_CRITICAL(&s_count_mux)" in port and "portEXIT_CRITICAL(&s_count_mux)" in port
    assert "s_count_mux = portMUX_INITIALIZER_UNLOCKED" in MQTT       # no creation at start: it exists before the publish lock does
    assert CORE.count("refused_.note(") == 1 and "refused_.total" in CORE
    for name in ("bool send_ok(", "uint32_t note_refusal("):
        body = _method(CORE, name)
        assert body.index("count_lock()") < body.index("count_unlock()")
    assert "publish_unstarted(m, r)" in _method(CORE, "BusPublishResult publish(const BusPublish& m)")


def test_esp_mqtt_numbers_in_the_connect_sum_are_the_ones_of_the_source_this_tree_builds_with():
    """cyd/src/bus_mqtt_build.h cites esp-mqtt's lib/mqtt_msg.c; when the ESP-IDF is installed the numbers are read from it."""
    import os
    import pytest
    src = Path(os.path.expanduser("~/.platformio/packages/framework-espidf/components/mqtt/esp-mqtt/lib/mqtt_msg.c"))
    if not src.exists():
        pytest.skip("the ESP-IDF package is not installed here: %s" % src)
    text = src.read_text()
    build = (SRC / "bus_mqtt_build.h").read_text()
    assert int(re.search(r"#define MQTT_MAX_FIXED_HEADER_SIZE (\d+)", text).group(1)) == int(re.search(r"kMqttConnectFixed = (\d+);", build).group(1))
    assert int(re.search(r"#define MQTT_3_1_1_VARIABLE_HEADER_SIZE (\d+)", text).group(1)) == int(re.search(r"kMqttConnectVariable = (\d+);", build).group(1))
    assert "connection->outbound_message.length + len + 2 > connection->buffer_length" in text and "kMqttStringHead = 2;" in build


def test_the_native_build_test_runs_with_the_address_and_undefined_behaviour_sanitizers():
    ini = (REPO / "cyd" / "platformio.ini").read_text()
    env = ini[ini.index("[env:native_bus_build]"):]
    env = env[:env.index("\n[env:", 1)]
    assert "-fsanitize=address,undefined" in env and "-fno-sanitize-recover=all" in env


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
