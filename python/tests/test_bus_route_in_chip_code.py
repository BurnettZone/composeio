"""The chip code calls the routing in cyd/src/bus_route.h, in the order that makes a null safe.

bus_route.h is run by the host test native_bus_route.  What no host test can run is the code that calls it: the
transports' receive paths and the four drains are compiled for the chip only.  These tests read that source as text
and check the shape the routing needs: in each drain the route is asked before the first control consumer, a null is
handed to the scene before any of them, and no file decides about a null on its own.  They do not run the chip code;
they fail when its order is changed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "cyd" / "src"

CONTROL = ("bus_transport_on_bus_value(", "announce_on_bus_value(", "config_source_on_bus_value(",
           "bus_binding_on_bus_value(", "freshness_consume_heartbeat(", "asset_reload_bus_consume(",
           "restart_on_bus_value(")


def _function(name_file: str, signature: str) -> str:
    """The text of the function whose first line starts with `signature`, up to its closing brace at column 0."""
    text = (SRC / name_file).read_text()
    start = text.index(signature)
    end = text.index("\n}\n", start)
    return text[start:end]


def _first(body: str, names) -> int:
    hits = [body.index(n) for n in names if n in body]
    assert hits, f"none of {names} in the function"
    return min(hits)


DRAINS = [
    ("main.cpp", "static uint32_t drain_bus(", "BusStage::SceneDrain", True),
    ("qualia_main.cpp", "static uint32_t drain_bus(", "BusStage::SceneDrain", True),
    ("gauge_main.cpp", "static void drain_bus(", "BusStage::GaugeDrain", False),
]


@pytest.mark.parametrize("file,sig,stage,scene", DRAINS)
def test_the_route_is_asked_first_then_freshness_then_the_null_then_the_control_consumers(file, sig, stage, scene):
    body = _function(file, sig)
    route = body.index(f"bus_route({stage}")
    note = body.index("freshness_note_arrival(")
    unknown = body.index("freshness_note_wire_unknown(")
    first_control = _first(body, CONTROL)
    assert route < unknown < first_control
    assert route < note < first_control
    assert "route.fresh == BusFresh::Arrival" in body and "route.fresh == BusFresh::Unknown" in body
    if scene:
        null_to_scene = body.index("route.dest == BusDest::SceneNull")
        assert body.index("scene_on_bus_null(") > null_to_scene
        assert note < null_to_scene < first_control
    else:
        stop = body.index("route.dest == BusDest::Stop")
        assert note < stop < first_control


def test_the_boot_drain_drops_a_null_before_any_control_consumer():
    body = _function("main.cpp", "static void drain_control_plane(")
    route = body.index("bus_route(BusStage::BootDrain")
    assert route < _first(body, CONTROL)
    assert "BusDest::Stop" in body[route:route + 120]


def test_the_receive_paths_skip_the_intercepts_for_a_null_by_asking_the_route():
    for name in ("bus_uart.cpp", "bus_can.cpp"):
        text = (SRC / name).read_text()
        assert re.search(r"bus_route\(BusStage::Receive[^;]*?\.dest == BusDest::Sieve\s*&&\s*restart_on_bus_value\(", text, re.S), name
        assert "bus_empty_is_null(" in text, name
    text = (SRC / "bus_mqtt.cpp").read_text()
    assert re.search(r"bus_route\(BusStage::Receive[^;]*?\.dest == BusDest::Sieve\s*&&\s*rx_intercepted\(ev\)", text, re.S)
    assert "bus_empty_is_null(ev.type)" in (SRC / "bus_mqtt_read.h").read_text()     # the null of the MQTT step
    intercepts = _function("bus_mqtt.cpp", "static bool rx_intercepted(")
    assert _first(intercepts, ("restart_on_bus_value(",)) < _first(intercepts, ("bus_binding_on_bus_value(",))


FILES = ("main.cpp", "qualia_main.cpp", "gauge_main.cpp", "bus_uart.cpp", "bus_can.cpp", "bus_mqtt.cpp")


@pytest.mark.parametrize("name", FILES)
def test_no_file_decides_about_a_null_on_its_own(name):
    text = (SRC / name).read_text()
    assert not re.search(r"kind\s*[!=]=\s*BusEvent::Kind::Null", text), name
    assert not re.search(r"(type|f\.type)\s*==\s*BusMessageType::State\s*\)\s*\{\s*ev\.kind", text), name


@pytest.mark.parametrize("name", ("bus_uart.cpp", "bus_can.cpp"))
def test_the_sender_goes_through_the_refusal_not_the_bare_encoder(name):
    text = (SRC / name).read_text()
    assert "bus_send_text(" in text
    assert "bus_value_encode_str(" not in text


# ---- the MQTT code that counts a refused message and refuses a message it cannot build whole ----------------------

def test_a_message_too_large_or_in_parts_goes_through_the_counter_before_it_is_read():
    body = _function("bus_mqtt.cpp", "static void mqtt_event(")
    route = body.index("bus_mqtt_size_route(")
    drop = body.index("bus_mqtt_drop_oversize(")
    read = body.index("handle_data(")
    assert route < drop < read
    assert "if (say) note_message_refused(" in body
    text = (SRC / "bus_mqtt.cpp").read_text()
    assert "payload too large" not in text and "fragmented payload skipped" not in text   # the old line for every message


@pytest.mark.parametrize("fn", ("static void publish_drop_count(", "static void mqtt_publish_state(", "static void mqtt_publish_number("))
def test_every_publish_checks_that_message_and_topic_fit_before_it_sends(fn):
    body = _function("bus_mqtt.cpp", fn)
    fits = body.index("publish_fits(")
    seq = body.index("s_seq++")
    send = body.index("esp_mqtt_client_publish(")
    assert fits < seq < send
    assert "snprintf(payload" not in body and "snprintf(topic" not in body    # built by bus_mqtt_json.h, which says what it needed


def test_the_publish_check_is_the_one_that_counts():
    body = _function("bus_mqtt.cpp", "static bool publish_fits(")
    assert "bus_mqtt_send_ok(s_send_refused" in body and "if (!say) return false;" in body


def test_a_name_that_does_not_fit_is_not_subscribed_cut():
    text = (SRC / "bus_mqtt.cpp").read_text()
    assert len(re.findall(r"bus_name_whole\(", text)) == 2
    assert "kMaxNsBytes" in text and "static_assert(sizeof(CIO_TOPIC_PREFIX)" in text
