"""The generic do-not-hold mark: `BusMessage.hold` / `Namespace.hold`.

A periodic message that is worthless once stale (the liveness heartbeat, the
`_bus/time` tick) must not be held through a link drop and flushed on
reconnect: a receiver ages a message from its ARRIVAL ([CXC-FRESH-MONOTONIC]),
so a flushed beat for a node removed during the drop reads as a live node.

THE CARRIER. The namespace DECLARES `hold=False`; the bus stamps that onto each
outgoing `BusMessage.hold`; a transport with a hold queue drops such a message
while disconnected and counts it. The transport knows nothing about heartbeats
or namespaces. An ordinary message is still held and flushed, in order: the
network-loop / pre-connect behaviour ([CXC-SOB-PRE-START-HOLD]) must not regress, and each
check below that a
do-not-hold message is dropped is paired with an ordinary one that is not.

These assert on the WIRE (the fake client's publish log), not on intent.
"""
from __future__ import annotations

import json
import logging

import pytest

from composebus.bus import ComposeIOBus
from composebus.namespace import Namespace
from composebus.state_engine import StateEngine
from composeio.config import apply_config
from composeio.transport import BusMessage, MessageType
from composeio.transport_mqtt import MQTTTransport


class FakeClient:
    def __init__(self):
        self.published: list[tuple[str, dict]] = []

    def publish(self, topic, payload, qos=0, retain=False, properties=None):
        self.published.append((topic, json.loads(payload)))

    def subscribe(self, topic, qos=1, options=None, **kw):
        pass

    def message_callback_add(self, *a, **kw):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def namespaces(self) -> list[str]:
        return [p["ns"] for _, p in self.published]


def _wired() -> tuple[MQTTTransport, FakeClient]:
    t = MQTTTransport(broker="test.local", client_id="t")
    fake = FakeClient()
    t._client = fake                      # as start() leaves it; not connected
    return t, fake


def _msg(ns: str, value, *, hold: bool = True,
         mtype: MessageType = MessageType.STATE) -> BusMessage:
    return BusMessage(namespace=ns, value=value, type=mtype, scope="global",
                      hold=hold)


# --------------------------------------------------------------------------- #
# The transport honours the mark on the envelope
# --------------------------------------------------------------------------- #
def test_a_do_not_hold_message_sent_while_disconnected_is_never_sent_after_reconnect():
    t, fake = _wired()
    t._on_connect(fake, None, {}, 0)
    t._on_disconnect(fake, None, 7)
    assert not t.is_connected

    t.send(_msg("ordinary/a", 1))
    t.send(_msg("_bus/heartbeat", {"node": "gone"}, hold=False,
                mtype=MessageType.HEARTBEAT))
    t.send(_msg("ordinary/b", 2))
    t.send(_msg("_bus/time", 1700000000, hold=False,
                mtype=MessageType.TIME_SYNC))

    # held: only the ordinary ones; the two do-not-hold ones are counted
    assert [m.namespace for m in t._pending] == ["ordinary/a", "ordinary/b"]
    assert t.health()["pending"] == 2
    assert t.health()["pending_dropped"] == 2

    t._on_connect(fake, None, {}, 0)
    # the ordinary messages ARE flushed, in order; the marked ones never go out
    assert fake.namespaces() == ["ordinary/a", "ordinary/b"]
    assert t._pending == [] and t.health()["pending_dropped"] == 0

    # and once connected, the mark changes nothing: a marked message goes out
    t.send(_msg("_bus/heartbeat", {"node": "here"}, hold=False,
                mtype=MessageType.HEARTBEAT))
    assert fake.namespaces()[-1] == "_bus/heartbeat"


def test_an_ordinary_message_is_still_held_before_start_and_flushed_on_first_connect():
    """Negative control for the mark: the pre-start hold is untouched."""
    t = MQTTTransport(broker="test.local", client_id="t")
    t.send(_msg("fleet/roster", [1]))
    t.send(_msg("_bus/time", 1, hold=False, mtype=MessageType.TIME_SYNC))
    assert [m.namespace for m in t._pending] == ["fleet/roster"]
    assert t.health()["started"] is False
    fake = FakeClient()
    t._client = fake
    t._on_connect(fake, None, {}, 0)
    assert fake.namespaces() == ["fleet/roster"]


def test_dropping_marked_messages_is_not_reported_as_a_queue_overflow(caplog):
    t, fake = _wired()
    for i in range(10):
        t.send(_msg("_bus/time", i, hold=False, mtype=MessageType.TIME_SYNC))
    t.send(_msg("ordinary/a", 1))
    with caplog.at_level(logging.INFO, logger="composeio.transport.mqtt"):
        t._on_connect(fake, None, {}, 0)
    assert fake.namespaces() == ["ordinary/a"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING
                and "queue cap" in r.getMessage()]
    assert any("10 do-not-hold" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# The declaration: the namespace says it, the bus stamps it
# --------------------------------------------------------------------------- #
def test_the_heartbeat_and_time_namespaces_declare_hold_false_and_others_default_true():
    bus = ComposeIOBus(bus_id="b")
    assert bus.get_namespace("_bus/heartbeat").hold is False
    assert bus.get_namespace("_bus/time").hold is False
    assert bus.register_namespace("ordinary/x", "json").hold is True
    # a freshness re-declaration (how `_bus/heartbeat` is re-tuned) keeps it
    bus.register_namespace("_bus/heartbeat", "json", refresh_interval=0.5)
    assert bus.get_namespace("_bus/heartbeat").hold is False


def test_hold_false_is_refused_on_a_quiet_by_construction_namespace():
    with pytest.raises(ValueError, match="quiet_by_construction"):
        Namespace("throttle/left", StateEngine.from_config("json"),
                  quiet_by_construction=True, hold=False)
    ns = Namespace("rig/beat", StateEngine.from_config("json"),
                   refresh_interval=1.0, hold=False)
    with pytest.raises(ValueError, match="quiet_by_construction"):
        ns.declare_freshness(quiet_by_construction=True)


def test_yaml_declares_hold_false_in_the_freshness_block():
    bus = ComposeIOBus(bus_id="b")
    apply_config(bus, {"app": {"id": "t", "name": "t"}, "namespaces": [
        {"name": "rig/beat", "state_engine": "json",
         "freshness": {"refresh_interval": 2.0, "hold": False}},
        {"name": "rig/value", "state_engine": "json",
         "freshness": {"refresh_interval": 2.0}},
    ]})
    assert bus.get_namespace("rig/beat").hold is False
    assert bus.get_namespace("rig/value").hold is True
    assert bus.get_namespace("rig/beat").to_dict()["hold"] is False


def test_through_the_bus_a_beat_and_a_tick_made_while_disconnected_are_never_flushed():
    """End to end through the bus's own declaration, not a hand-set flag."""
    bus = ComposeIOBus(bus_id="hub",
                       default_plugins={"liveness", "time", "state_manager"})
    t, fake = _wired()
    bus.attach_connector(t, "global")
    bus.register_namespace("ordinary/x", "json", scope=bus.get_namespace(
        "_bus/time").scope)
    # not connected: beat, tick, and an ordinary state value
    bus.publish_heartbeat()
    bus._time_engine.publish_bus_time()
    bus.publish_state("ordinary/x", {"v": 1})
    assert [m.namespace for m in t._pending] == ["ordinary/x"]
    assert t.health()["pending_dropped"] == 2
    t._on_connect(fake, None, {}, 0)
    assert fake.namespaces() == ["ordinary/x"]
    # connected: the same publishers reach the wire at once
    bus.publish_heartbeat()
    assert fake.namespaces()[-1] == "_bus/heartbeat"


def test_a_publishers_own_hold_false_is_kept_on_a_namespace_that_holds():
    bus = ComposeIOBus(bus_id="b")
    t, fake = _wired()
    bus.attach_connector(t, "global")
    bus.register_namespace("ordinary/x", "json")
    bus.send_message(_msg("ordinary/x", 1, hold=False))
    bus.send_message(_msg("ordinary/x", 2))
    assert [m.value for m in t._pending] == [2]


# The peer link's case of this mark moved with the peer transport to composebus
# (python/composebus/tests/peer/test_peer_tick_and_hold.py).
