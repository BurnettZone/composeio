"""A name is kept whole or refused, on every transport (cyd/src/bus_name.h).

bus_name.h is run by the host test native_bus_name.  The three transports are compiled for the chip only, so these tests
read them as text for the shape the host test cannot reach: MQTT resolves a message's name with bus_ns_resolve and
drops the message when the name is too long or unreadable (before anything else is done with it), and every
subscription on every transport checks the name before it is stored.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "cyd" / "src"
MQTT = (SRC / "bus_mqtt.cpp").read_text()
UART = (SRC / "bus_uart.cpp").read_text()
CAN = (SRC / "bus_can.cpp").read_text()


def _function(text: str, signature: str) -> str:
    start = text.index(signature)
    return text[start:text.index("\n}\n", start)]


def test_mqtt_resolves_a_name_in_one_place_and_never_cuts_it():
    assert MQTT.count("bus_ns_resolve(") == 0          # the delivery path is in bus_mqtt_read.h, the confirm exception in bus_head.h
    assert (SRC / "bus_mqtt_read.h").read_text().count("bus_ns_resolve(") == 1
    assert (SRC / "bus_head.h").read_text().count("bus_ns_resolve(") == 1
    assert not re.search(r'snprintf\(\s*ev\.ns\b', MQTT), "a name copied with snprintf is kept cut"
    assert "extract_ns(" not in MQTT, "one place resolves a name"


def test_a_message_with_a_name_that_cannot_be_kept_is_dropped_and_counted_before_it_is_read():
    # the order and the count are held by the host test (native_bus_read); here, that the line for it is written
    body = _function(MQTT, "static void say_refused(")
    assert "if (r.field == BusHeadField::Ns) say_name_refused(topic, topic_len, r.ns_why);" in body
    read = (SRC / "bus_mqtt_read.h").read_text()
    resolve = read.index("bus_ns_resolve(")
    assert resolve < read.index('bus_json_value(in.payload, "val")')
    refusal = read[resolve:read.index('bus_json_value(in.payload, "val")')]
    assert "BusNsFrom::TooLong" in refusal and "BusNsFrom::Unreadable" in refusal and "return;" in refusal


def test_the_refusal_of_a_name_is_counted_with_the_other_refusals():
    # the step counts a refused name once, in the board's counter; its line counts nothing; a subscription counts itself
    body = _function(MQTT, "static void note_subscription_refused(")
    assert "s_refused.note(" in body and "s_refused.total" in body
    body = _function(MQTT, "static void say_name_refused(")
    assert "s_refused.note(" not in body and "s_refused.total" in body
    read = (SRC / "bus_mqtt_read.h").read_text()
    assert "bus_read_refuse(BusHeadField::Ns" in read


def test_mqtt_subscriptions_check_the_name_before_they_store_it():
    for fn in ("static void mqtt_add_subscription(", "static void mqtt_set_subscriptions("):
        body = _function(MQTT, fn)
        assert body.index("bus_name_whole(") < body.index("snprintf(s_"), fn
        assert "note_subscription_refused(" in body, fn


def test_uart_and_can_check_the_name_before_a_subscription_is_stored():
    for text, counter in ((UART, "s_refused"), (CAN, "s_name_refused")):
        assert f"if (%s.note(esp_timer_get_time()))" % counter in text
        sub = text[text.index("void subscribe(const char* ns) override {"):]
        assert sub.index("name_fits(ns)") < sub.index("register_ns("), "persistent"
        sets = text[text.index("void set_subscriptions("):]
        assert sets.index("name_fits(ns[i])") < sets.index("register_ns("), "set"
        assert "char ns[kBusNameBytes];" in text


def test_the_event_holds_a_name_in_the_room_the_rule_gives_it():
    assert "static_assert(sizeof(ev.ns) == kBusNameBytes" in (SRC / "bus_mqtt_read.h").read_text()
    assert "static constexpr size_t kMaxNsBytes = kBusNameBytes;" in MQTT
