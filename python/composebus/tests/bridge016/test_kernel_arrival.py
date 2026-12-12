"""The arrival stamp the bus writes, and the transport id it stamps, CMP-COMPOSEBUS-KERNEL.

Requirements: REQ-BUS-ARRIVAL-STAMP, REQ-TRANSPORT-ID. Each
test is one scenario. The stubs are the in-memory transports of kernel_support.
"""

import pytest

from composebus.transport import BusMessage, MessageType
from composebus.transport_local import LocalTransport

from kernel_support import KindStub, OddStub, PlainStub, StampingStub, Monitor

STATE = MessageType.STATE


def test_scen_arrival_stamp_on_an_unmigrated_transport(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    bus = make_bus(bus_id="k")
    first = PlainStub()
    second = PlainStub(transport_id="tp-b")
    bus.attach_connector(first, "global")
    mon = Monitor(bus)
    subscriber_values = []
    bus.subscribe(name, lambda ns_name, new, old: subscriber_values.append(new))
    bus.start(announce_time=False)

    # The id read is the base kind.
    assert first.transport_id == "transport"

    first.deliver(BusMessage(namespace=name, type=STATE, value=1,
                             source="fx-node", gw=""))
    arrived = [m for m in mon.seen if m.source == "fx-node"]
    assert len(arrived) == 1
    assert subscriber_values == [1]
    assert arrived[0].arrived_via == "transport"
    assert arrived[0].via_gateway is False

    snap = bus.attachments()
    assert set(snap.transports) == {"transport"}
    # The base Transport.allows: an unmigrated transport allows nothing.
    assert snap.transports["transport"](name) is False

    bus.attach_connector(second, "global")
    assert "tp-b" in bus.attachments().transports

    third = PlainStub()
    with pytest.raises(ValueError, match="transport"):
        bus.attach_connector(third, "global")
    # The bus keeps the first two.
    assert set(bus.attachments().transports) == {"transport", "tp-b"}


def test_scen_arrival_stamp_preset_by_a_local_publisher(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    bus = make_bus(bus_id="k")
    can = PlainStub(transport_id="can")
    mqtt = StampingStub(transport_id="mqtt", stamp="can:7")
    bus.attach_connector(can, "global")
    bus.attach_connector(mqtt, "global")
    mon = Monitor(bus)
    bus.start(announce_time=False)

    local = BusMessage(namespace=name, type=STATE, value=1,
                       arrived_via="can:7", via_gateway=True)
    bus.send_message(local)
    # The local publish comes back to the monitor once, with the bus's own
    # arrival fields, and is not stamped or dispatched a second time.
    own = [m for m in mon.seen if m.namespace == name and m.value == 1]
    assert len(own) == 1
    assert own[0].arrived_via == ""
    assert own[0].via_gateway is False

    # The mqtt stub writes can:7; the bus overwrites the transport id and keeps the detail.
    mqtt.deliver(BusMessage(namespace=name, type=STATE, value=2, source="fx-node"))
    delivered = [m for m in mon.seen if m.namespace == name and m.value == 2]
    assert len(delivered) == 1
    assert delivered[0].arrived_via == "mqtt:7"


def test_scen_arrival_stamp_on_a_shared_in_process_transport(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    shared = LocalTransport()
    x = make_bus(bus_id="X", local_transport=shared)
    y = make_bus(bus_id="Y", local_transport=shared)
    # Each bus has the shared transport in its registry, under the inproc id.
    assert "inproc" in x.attachments().transports
    assert "inproc" in y.attachments().transports

    x_mon = Monitor(x)
    y_mon = Monitor(y)
    x_values = []
    y_values = []
    x.subscribe(name, lambda n, new, old: x_values.append(new))
    y.subscribe(name, lambda n, new, old: y_values.append(new))
    x.start(announce_time=False)
    y.start(announce_time=False)

    # X publishes first.
    x.publish_state(name, 1, source="x-mod")
    y_arrivals = [m for m in y_mon.seen if m.namespace == name and m.value == 1]
    assert len(y_arrivals) == 1
    assert y_arrivals[0].arrived_via == "inproc"
    assert y_arrivals[0].via_gateway is False
    assert y_values.count(1) == 1

    x_own = [m for m in x_mon.seen if m.namespace == name and m.value == 1]
    assert len(x_own) == 1
    assert x_own[0].arrived_via == ""
    assert x_values.count(1) == 1

    # Then Y publishes; its own publish reaches its subscriber once, unstamped.
    y.publish_state(name, 2, source="y-mod")
    y_own = [m for m in y_mon.seen if m.namespace == name and m.value == 2]
    assert len(y_own) == 1
    assert y_own[0].arrived_via == ""
    assert y_values.count(2) == 1


def test_scen_transport_id_on_test_transports(ns, make_bus):
    name = ns["NS-THROTTLE-LEFT"]["name"]
    bus = make_bus(bus_id="k")
    a = KindStub()
    b = KindStub(transport_id="stub-b")
    bus.attach_connector(a, "global")
    bus.attach_connector(b, "global")
    mon = Monitor(bus)
    bus.start(announce_time=False)

    assert a.transport_id == "stub"
    assert b.transport_id == "stub-b"

    a.deliver(BusMessage(namespace=name, type=STATE, value=1, source="fx-node"))
    b.deliver(BusMessage(namespace=name, type=STATE, value=2, source="fx-node"))
    by_value = {m.value: m.arrived_via for m in mon.seen if m.namespace == name}
    assert by_value[1] == "stub"
    assert by_value[2] == "stub-b"

    # The id is read-only.
    with pytest.raises(AttributeError):
        a.transport_id = "other"
    assert a.transport_id == "stub"

    third = KindStub()
    with pytest.raises(ValueError, match="stub"):
        bus.attach_connector(third, "global")

    # A transport id containing a colon is refused: built, attached, and as a bridge id.
    with pytest.raises(ValueError, match="st:7"):
        KindStub(transport_id="st:7")
    odd = OddStub()
    with pytest.raises(ValueError, match="x:y"):
        bus.attach_connector(odd, "global")
    with pytest.raises(ValueError, match="br:1"):
        bus.attach_bridge("br:1", lambda n: True)

    snap = bus.attachments()
    assert set(snap.transports) == {"stub", "stub-b"}
    assert len(snap.bridges) == 0
