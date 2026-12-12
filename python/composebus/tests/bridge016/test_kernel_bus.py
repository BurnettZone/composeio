"""Commands, namespace event age, sequence numbers and priority tiers, CMP-COMPOSEBUS-KERNEL.

Requirements: REQ-BRIDGE-DECLARE-COMMAND-EXPIRY, REQ-BRIDGE-NAMESPACE-EVENT-MAX-AGE,
REQ-SEQ-FIELD-AT-BRIDGE, REQ-BUS-PRIORITY-TIER-TABLE. Each test
is one scenario.
"""

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import (
    DEFAULT_PRIORITY,
    PRIORITY_BULK,
    PRIORITY_LIVE_CONTROL,
    BusMessage,
    MessageType,
)

from kernel_support import Monitor

STATE = MessageType.STATE
EVENT = MessageType.EVENT


def test_scen_declare_command_with_and_without_expiry(ns, make_bus):
    go = ns["NS-CMD-GO"]["name"]
    stop = "cmd/stop"
    brief = "cmd/brief"
    bad = "cmd/bad"
    bus = make_bus(bus_id="k")
    mon = Monitor(bus)
    bus.start(announce_time=False)

    bus.declare_command(go, expiry_s=1)
    bus.declare_command(stop)
    bus.declare_command(brief, expiry_s=0.0004)
    with pytest.raises(ValueError):
        bus.declare_command(bad, expiry_s=0)

    assert bus.get_namespace(go).command is True
    assert bus.get_namespace(go).expiry_s == 1
    assert bus.get_namespace(stop).command is True
    assert bus.get_namespace(stop).expiry_s is None

    bus.publish_state(go, "first", source="app")
    bus.publish_state(stop, "stop", source="app")
    bus.publish_state(brief, "brief", source="app")
    # A publisher that sets ttl_ms on its own message keeps its value.
    bus.send_message(BusMessage(namespace=go, type=STATE, value="explicit",
                                source="app", ttl_ms=300))

    by_value = {m.value: m for m in mon.seen}
    assert by_value["first"].ttl_ms == 1000
    assert by_value["stop"].ttl_ms is None
    assert by_value["brief"].ttl_ms == 1
    assert by_value["explicit"].ttl_ms == 300


def test_scen_namespace_event_max_age_set_at_registration(ns, make_bus):
    ping = ns["NS-EV-PING"]["name"]
    slow = "ev/slow"
    bad = "ev/bad"
    bus = make_bus(bus_id="k")

    bus.register_namespace(ping, engine_config="json")
    bus.register_namespace(slow, engine_config="json", event_max_age_s=5)
    with pytest.raises(ValueError):
        bus.register_namespace(bad, engine_config="json", event_max_age_s=0)

    assert bus.get_namespace(ping).event_max_age_s == 60
    assert bus.get_namespace(slow).event_max_age_s == 5


def test_scen_seq_counter_per_namespace(ns, make_bus):
    fx882 = ns["NS-FX-882"]["name"]
    fx5460 = ns["NS-FX-5460"]["name"]
    bus = make_bus(bus_id="k")
    mon = Monitor(bus)
    bus.start(announce_time=False)

    bus.publish_state(fx882, 1)
    bus.publish_state(fx5460, 1)
    bus.publish_state(fx882, 2)

    assert [m.sequence for m in mon.seen if m.namespace == fx882] == [1, 2]
    assert [m.sequence for m in mon.seen if m.namespace == fx5460] == [1]


def test_scen_seq_counter_per_source(ns, make_bus):
    name = ns["NS-FX-882"]["name"]
    bus = make_bus(bus_id="k")
    mon = Monitor(bus)
    bus.start(announce_time=False)

    bus.publish_event(name, "ping", {"n": 1}, source="fx-a")
    bus.publish_event(name, "ping", {"n": 2}, source="fx-b")
    bus.publish_event(name, "ping", {"n": 3}, source="fx-a")
    bus.publish_event(name, "ping", {"n": 4}, source="fx-b")

    events = [m for m in mon.seen if m.namespace == name and m.type == EVENT]
    # The order the bus delivered them is the order recorded.
    assert [m.source for m in events] == ["fx-a", "fx-b", "fx-a", "fx-b"]
    assert [m.sequence for m in events if m.source == "fx-a"] == [1, 2]
    assert [m.sequence for m in events if m.source == "fx-b"] == [1, 2]


def test_scen_priority_tier_tables_of_two_buses(ns):
    boat = ns["NS-BOAT1-THROTTLE-X"]["name"]
    throttle = ns["NS-THROTTLE-X"]["name"]
    b1 = ComposeIOBus(bus_id="b1")
    b2 = ComposeIOBus(bus_id="b2")
    assert b1.register_namespace_priority(boat, PRIORITY_LIVE_CONTROL) == PRIORITY_LIVE_CONTROL
    # A tier already registered is never overwritten; the earlier tier is returned.
    assert b1.register_namespace_priority(boat, PRIORITY_BULK) == PRIORITY_LIVE_CONTROL
    with pytest.raises(ValueError):
        b1.register_namespace_priority(boat, 9)

    assert b1.priority_for_namespace(boat) == PRIORITY_LIVE_CONTROL
    assert b2.priority_for_namespace(boat) == DEFAULT_PRIORITY
    assert b1.priority_for_namespace(throttle) == PRIORITY_LIVE_CONTROL
    assert b2.priority_for_namespace(throttle) == PRIORITY_LIVE_CONTROL
    assert b1.priority_for(boat, MessageType.LOG_ENTRY) == PRIORITY_BULK
