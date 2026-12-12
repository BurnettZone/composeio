"""`ComposeIOBus.publish_entry(msg, transport_id)` (composebus 0.1.6,
[REQ-BUS-PUBLISH-ENTRY]): a foreign frame that a host puts on its bus runs
EXACTLY the local publish path, and every LOCAL delivery sees a copy stamped
`arrived_via = transport_id`, `via_gateway` False. Not locked.
"""
from __future__ import annotations

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport

NS = "entry/pump"
STATE, EVENT = MessageType.STATE, MessageType.EVENT


class Recorder(Transport):
    """A connector that records what the bus hands it."""

    kind = "rec"

    def __init__(self, transport_id=None):
        super().__init__(transport_id=transport_id)
        self.sent: list[BusMessage] = []

    def send(self, message):
        self.sent.append(message)

    def subscribe(self, namespace, callback):
        pass

    def subscribe_all(self, callback):
        pass

    def unsubscribe(self, namespace, callback):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True


@pytest.fixture
def world():
    bus = ComposeIOBus(bus_id="host")
    entry = Recorder("plugin-x")
    wire = Recorder("wire")
    local = Recorder("side")
    bus.attach_connector(entry, "local")
    bus.attach_connector(local, "local")
    bus.attach_connector(wire, "global")
    seen, hooked = [], []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NS else None)
    bus.register_post_publish_hook(
        lambda ns, v: hooked.append((ns, v)) if ns == NS else None)
    bus.start(announce_time=False)
    try:
        yield bus, wire, local, seen, hooked
    finally:
        bus.stop()


def _mine(msgs):
    return [m for m in msgs if m.namespace == NS]


def test_every_local_delivery_is_stamped_and_the_wire_is_not(world):
    bus, wire, local, seen, hooked = world
    frame = BusMessage(namespace=NS, type=STATE, value=5, source="plugin:x")
    bus.publish_entry(frame, "plugin-x")
    assert [(m.arrived_via, m.via_gateway) for m in seen] == [("plugin-x", False)]
    assert [m.arrived_via for m in _mine(local.sent)] == ["plugin-x"]
    assert [m.arrived_via for m in _mine(bus.message_log)] == ["plugin-x"]
    (out,) = _mine(wire.sent)
    assert (out.arrived_via, out.via_gateway, out.value, out.source) == (
        "", False, 5, "plugin:x")
    assert "arrived_via" not in out.to_json()
    # the local copy and the wire copy are one publish: same seq and ordinal
    assert (seen[0].sequence, seen[0].publish_ordinal) == (
        out.sequence, out.publish_ordinal)
    assert hooked == [(NS, 5)]
    assert bus.get_state(NS) == 5
    # the caller's object is never written
    assert (frame.arrived_via, frame.loopback_token, frame.publish_ordinal) == (
        "", None, None)


def test_an_event_takes_the_same_path(world):
    bus, wire, local, seen, hooked = world
    bus.publish_entry(BusMessage(namespace=NS, type=EVENT, event_type="go",
                                 data={"n": 1}, source="plugin:x"), "plugin-x")
    assert [(m.arrived_via, m.event_type, m.data) for m in seen] == [
        ("plugin-x", "go", {"n": 1})]
    assert [m.arrived_via for m in _mine(wire.sent)] == [""]


def test_a_whitelist_that_excludes_the_source_refuses_it(world):
    bus, wire, local, seen, hooked = world
    bus.ensure_namespace(NS).access_publish = ["someone-else"]
    bus.publish_entry(BusMessage(namespace=NS, type=STATE, value=1,
                                 source="plugin:x"), "plugin-x")
    assert (seen, _mine(wire.sent), hooked) == ([], [], [])
    assert bus.get_state(NS) != 1


def test_a_plain_local_publish_is_unchanged(world):
    bus, wire, local, seen, hooked = world
    bus.publish_state(NS, 3, source="me")
    assert [m.arrived_via for m in seen] == [""]
    assert [m.arrived_via for m in _mine(local.sent)] == [""]


def test_an_unattached_transport_id_raises_and_publishes_nothing(world):
    bus, wire, local, seen, hooked = world
    with pytest.raises(ValueError, match="not attached"):
        bus.publish_entry(BusMessage(namespace=NS, type=STATE, value=1,
                                     source="plugin:y"), "plugin-y")
    assert (seen, _mine(wire.sent), hooked) == ([], [], [])


def test_a_type_other_than_state_or_event_raises(world):
    bus = world[0]
    with pytest.raises(ValueError, match="HEARTBEAT"):
        bus.publish_entry(BusMessage(namespace=NS, type=MessageType.HEARTBEAT,
                                     source="plugin:x"), "plugin-x")
