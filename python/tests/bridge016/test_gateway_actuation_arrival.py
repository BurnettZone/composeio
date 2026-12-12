"""Acceptance tests, CMP-GATEWAY-IDENTITY: the actuation table and the arrival annotation.

Covers REQ-TRANSPORT-ACTUATION-ALLOW, REQ-ACTUATION-ALLOW-AT-ATTACH,
REQ-ARRIVED-VIA-ANNOTATION and REQ-TRANSPORT-ID (the id a transport contributes
to its arrival annotation). Scenario ids are quoted in each docstring. Names
that only exist in 0.1.6 are imported inside the test that uses them.
"""

from __future__ import annotations

import logging

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport
from composebus.transport_local import LocalTransport
from composeio.transport_can import CANTransport
from composeio.transport_mqtt import MQTTTransport
from composeio.transport_uart import UARTTransport


class _StubTransport(Transport):
    """A minimal transport with no id of its own and no allows override.

    It is attachable to a bus and nothing more. Scenarios that need one say so.
    """

    def __init__(self):
        super().__init__()

    def send(self, message):
        return None

    def subscribe(self, namespace, callback):
        return None

    def subscribe_all(self, callback):
        return None

    def unsubscribe(self, namespace, callback):
        return None

    def start(self):
        return None

    def stop(self):
        return None

    @property
    def is_connected(self) -> bool:
        return True


def _state_from_node(channel: str, node_id: int, namespace: str, value=1):
    """A second CAN node puts one STATE on the segment, with src `node_id`."""
    sender = CANTransport(channel=channel, backend="loopback", node_id=node_id)
    sender.send(BusMessage(namespace=namespace, type=MessageType.STATE,
                           value=value, scope="global"))
    return sender


# --------------------------------------------------------------------------- #
# REQ-TRANSPORT-ACTUATION-ALLOW
# --------------------------------------------------------------------------- #

def test_scen_actuation_allow_on_built_in_transports(ns, can_channel):
    """SCEN-ACTUATION-ALLOW-ON-BUILT-IN-TRANSPORTS.

    A LocalTransport, an MQTTTransport, a CAN loopback transport and a
    UARTTransport, each built twice (default actuation_allow, then ["throttle/*"]),
    none connected. allows(throttle/left) and allows(fx/882) are read on each,
    and actuation_allow is read.
    """
    builders = {
        "local": lambda allow: LocalTransport(actuation_allow=allow),
        "mqtt": lambda allow: MQTTTransport(actuation_allow=allow),
        "can": lambda allow: CANTransport(channel=can_channel, backend="loopback",
                                          actuation_allow=allow),
        "uart": lambda allow: UARTTransport(actuation_allow=allow),
    }
    for kind, build in builders.items():
        default = build(())
        assert default.allows(ns.throttle_left) is False, kind
        assert default.allows(ns.fx_882) is False, kind
        assert default.actuation_allow == (), kind

        wildcard = build(["throttle/*"])
        assert wildcard.allows(ns.throttle_left) is True, kind
        assert wildcard.allows(ns.fx_882) is False, kind
        assert wildcard.actuation_allow == ("throttle/*",), kind


def test_scen_actuation_allow_replaced_at_run_time(ns, can_channel):
    """SCEN-ACTUATION-ALLOW-REPLACED-AT-RUN-TIME.

    A bus with a CAN loopback transport attached under "can" with
    actuation_allow ["throttle/left"]. The transport delivers a frame with src 7
    for throttle/left; then set_actuation_allow([]) and a second frame; then
    set_actuation_allow(["throttle/left"]) and a third frame. After each frame,
    the transport's allows and the snapshot's allows for "can" are read.
    """
    bus = ComposeIOBus(bus_id="gw-replace")
    can = CANTransport(channel=can_channel, backend="loopback",
                       actuation_allow=[ns.throttle_left])
    bus.attach_connector(can, "global")
    can.subscribe(ns.throttle_left, lambda msg: None)
    bus.start(announce_time=False)
    try:
        _state_from_node(can_channel, 7, ns.throttle_left)
        assert can.allows(ns.throttle_left) is True
        assert bus.attachments().transports["can"](ns.throttle_left) is True

        can.set_actuation_allow([])
        _state_from_node(can_channel, 7, ns.throttle_left)
        assert can.allows(ns.throttle_left) is False
        assert bus.attachments().transports["can"](ns.throttle_left) is False

        can.set_actuation_allow([ns.throttle_left])
        _state_from_node(can_channel, 7, ns.throttle_left)
        assert can.allows(ns.throttle_left) is True
        assert bus.attachments().transports["can"](ns.throttle_left) is True

        assert "can" in bus.attachments().transports  # attached throughout
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# REQ-ACTUATION-ALLOW-AT-ATTACH
# --------------------------------------------------------------------------- #

def test_scen_wildcard_table_attached_after_protect(ns, can_channel, caplog):
    """SCEN-WILDCARD-TABLE-ATTACHED-AFTER-PROTECT.

    mark_protected("jumpdrive/relay") has been called on the bus. A CAN loopback
    transport built with ["jumpdrive/*", "throttle/left"] is attached under its
    default id "can": exactly one warning, during that attach, naming "can", the
    pattern "jumpdrive/*" and the name "jumpdrive/relay", and none for the exact
    pattern "throttle/left". A LocalTransport built with ["throttle/*"] is then
    attached as a local connector under "inproc" and logs none. Both attachments
    are listed and each table reads back as it was built.
    """
    caplog.set_level(logging.WARNING)
    bus = ComposeIOBus(bus_id="gw-wildcard")
    bus.mark_protected("jumpdrive/relay")

    can = CANTransport(channel=can_channel, backend="loopback",
                       actuation_allow=["jumpdrive/*", ns.throttle_left])
    before = len(caplog.records)  # construction must not warn: only the attach
    bus.attach_connector(can, "global")
    first = [r for r in caplog.records[before:] if r.levelno >= logging.WARNING]

    assert len(first) == 1, [r.getMessage() for r in first]
    text = first[0].getMessage()
    assert "can" in text
    assert "jumpdrive/*" in text
    assert "jumpdrive/relay" in text
    assert ns.throttle_left not in text  # the exact pattern gives none

    local = LocalTransport(actuation_allow=["throttle/*"])
    before = len(caplog.records)
    bus.attach_connector(local, "local")
    second = [r for r in caplog.records[before:] if r.levelno >= logging.WARNING]
    assert second == []  # its wildcard covers no protected name

    attached = bus.attachments()
    assert "can" in attached.transports
    assert "inproc" in attached.transports
    assert can.actuation_allow == ("jumpdrive/*", ns.throttle_left)
    assert local.actuation_allow == ("throttle/*",)


# --------------------------------------------------------------------------- #
# REQ-ARRIVED-VIA-ANNOTATION (and the transport id it cites, REQ-TRANSPORT-ID)
# --------------------------------------------------------------------------- #

def test_scen_arrived_via_not_serialised(ns):
    """SCEN-ARRIVED-VIA-NOT-SERIALISED.

    A BusMessage on throttle/left with arrived_via "can:13" and gw "" goes
    through to_json and from_json. The dict has no arrived_via key, and the
    message read back has arrived_via "" and is not relayed.
    """
    from composebus.transport import is_relayed

    original = BusMessage(namespace=ns.throttle_left, type=MessageType.STATE,
                          value=1, arrived_via="can:13", gw="")
    as_json = original.to_json()
    assert "arrived_via" not in as_json

    copy = BusMessage.from_json(as_json)
    assert copy.arrived_via == ""
    assert is_relayed(copy) is False
    # UNTESTABLE-AS-WRITTEN: "is_relayed is true for the original". With only
    # arrived_via "can:13" and gw "" set, REQ-RELAYED-DETERMINATION gives False:
    # is_relayed reads gw, via_gateway and the legacy mark, never arrived_via, and
    # the view does not set via_gateway on the original. Not asserted.


def test_scen_transport_id_set_and_read(ns, can_channel):
    """SCEN-TRANSPORT-ID-SET-AND-READ.

    Two CAN loopback transports on one bus, the first built with no id (so "can")
    and the second with "can-b", and a UART transport with no id. transport_id
    is read on each. A frame with src 7 for throttle/left reaches each CAN
    transport, and the delivered messages carry arrived_via "can:7" and
    "can-b:7". The first transport's id cannot be assigned. A third CAN transport
    built with id "can" is refused at attach, and the bus keeps the first two.
    """
    bus = ComposeIOBus(bus_id="gw-ids")
    chan_a = can_channel
    chan_b = f"{can_channel}-b"

    can_a = CANTransport(channel=chan_a, backend="loopback")
    can_b = CANTransport(channel=chan_b, backend="loopback", transport_id="can-b")
    uart = UARTTransport()

    assert can_a.transport_id == "can"
    assert can_b.transport_id == "can-b"
    assert uart.transport_id == "uart"

    bus.attach_connector(can_a, "global")
    bus.attach_connector(can_b, "remote")

    delivered: list = []

    def _record(msg):
        if msg.namespace == ns.throttle_left:
            delivered.append(msg)

    bus.on_message(_record)
    can_a.subscribe(ns.throttle_left, lambda msg: None)
    can_b.subscribe(ns.throttle_left, lambda msg: None)
    bus.start(announce_time=False)
    try:
        _state_from_node(chan_a, 7, ns.throttle_left)
        _state_from_node(chan_b, 7, ns.throttle_left)
        assert sorted(m.arrived_via for m in delivered) == ["can-b:7", "can:7"]

        with pytest.raises(AttributeError):
            can_a.transport_id = "renamed"
        assert can_a.transport_id == "can"

        third = CANTransport(channel=f"{can_channel}-c", backend="loopback",
                             transport_id="can")
        with pytest.raises(ValueError, match="can"):
            bus.attach_connector(third, "local")
        attached = bus.attachments()
        assert "can" in attached.transports
        assert "can-b" in attached.transports
    finally:
        bus.stop()


def test_scen_ids_containing_a_colon(can_channel):
    """SCEN-IDS-CONTAINING-A-COLON.

    A bus with no connector and no bridge. A CAN loopback transport built with
    transport_id "can:7", attach_bridge("br:1", ...), and a third-party transport
    whose transport_id property returns "x:y" attached with attach_connector:
    each raises ValueError naming the id and the colon, and attachments() keeps
    no transport and no bridge.
    """
    bus = ComposeIOBus(bus_id="gw-colon")

    with pytest.raises(ValueError, match="can:7"):
        CANTransport(channel=can_channel, backend="loopback",
                     transport_id="can:7")

    with pytest.raises(ValueError, match="br:1"):
        bus.attach_bridge("br:1", lambda name: True)

    class _ColonTransport(_StubTransport):
        @property
        def transport_id(self) -> str:
            return "x:y"

    with pytest.raises(ValueError, match="x:y"):
        bus.attach_connector(_ColonTransport(), "global")

    attached = bus.attachments()
    assert dict(attached.transports) == {}
    assert dict(attached.bridges) == {}
