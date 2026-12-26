"""The MQTT chip code builds its messages with bus_mqtt_json.h and reads its strings with bus_json_text.h.

Both headers are run by host tests (native_mqtt_json, native_mailbox).  bus_mqtt.cpp is compiled for the chip only, so
these tests read it as text for the shape the host tests cannot reach: no JSON is built by hand, a value is read with
the reader that understands every JSON escape, and the sender says why a message was not sent.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "cyd" / "src"
MQTT = (SRC / "bus_mqtt.cpp").read_text()


def test_no_json_is_built_by_hand_in_the_mqtt_transport():
    assert '\\"val\\"' not in MQTT and '\\"ns\\"' not in MQTT
    assert "bus_mqtt_state_text(" in MQTT and "bus_mqtt_state_number(" in MQTT and "bus_mqtt_topic(" in MQTT


def test_a_received_value_is_read_with_the_full_json_reader():
    # the value is read in bus_mqtt_read.h (run by native_bus_read); the chip code only says why one was refused
    read = (SRC / "bus_mqtt_read.h").read_text()
    start = read.index("const char* val = bus_json_value(in.payload, \"val\");")
    body = read[start:start + 900]
    assert "bus_json_read(val, ev.str, sizeof(ev.str))" in body
    assert "BusJsonRead::TooLong" in body and "bus_val_counts(got)" in body
    assert "say_text_unreadable(" in MQTT and "say_text_refused(" in MQTT


def test_the_sender_says_why_a_message_was_not_sent():
    start = MQTT.index("static bool publish_fits(")
    body = MQTT[start:MQTT.index("static void say_text_unreadable", start)]
    for code in ("kBusJsonInvalidText", "kBusJsonNotFinite", "kBusTopicWildcard"):
        assert code in body, code


def test_every_publish_checks_before_it_sends():
    for fn in ("mqtt_publish_state", "mqtt_publish_number", "publish_drop_count"):
        start = MQTT.index(f"static void {fn}(")
        body = MQTT[start:MQTT.index("\n}\n", start)]
        assert body.index("publish_fits(") < body.index("esp_mqtt_client_publish("), fn
        assert re.search(r"if \(!publish_fits\(.*\)\) return;", body), fn
