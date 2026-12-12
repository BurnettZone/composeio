"""Regression tests from an independent review: the ActuationGuard against the spec
(IF-ACTUATION-GUARD, REQ-PEER-ACTUATION-GUARD-*, REQ-PEER-GUARD-*), and the guard's memory being
per instance. Written from the spec; every test names the fault it is meant to catch."""

from __future__ import annotations

import logging

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType
from peer_support import Actuator, Stub, TableStub, deliver_over, hand_to_guard, state


def _bus(name="edge"):
    bus = ComposeIOBus(bus_id=name)
    return bus


def _faults(bus):
    got = []
    bus.subscribe_events("_bus/fault", lambda n, t, d: got.append(dict(d)))
    return got


# --------------------------------------------------------------------------- #
# The warn-once / publish-once memory is PER GUARD INSTANCE. No module reload here.
# --------------------------------------------------------------------------- #
def test_second_guard_starts_clean_without_reload(caplog):
    from composebus.peer.provenance import ActuationGuard
    bus = _bus()
    can = TableStub("can", actuation_allow=())
    bus.attach_connector(can, "global")
    bus.start(announce_time=False)
    faults = _faults(bus)
    try:
        g1 = ActuationGuard(bus)
        g1.protect("jumpdrive/relay", Actuator())
        with caplog.at_level(logging.WARNING, logger="composebus.peer.provenance"):
            deliver_over(can, state("jumpdrive/relay", "a"), "can:7")
            deliver_over(can, state("jumpdrive/relay", "b"), "can:7")
        assert [f["refusal"] for f in faults] == ["not-allowed"]
        g1.close()

        g2 = ActuationGuard(bus)            # a NEW guard, same process, no reload
        g2.protect("jumpdrive/relay", Actuator())
        with caplog.at_level(logging.WARNING, logger="composebus.peer.provenance"):
            deliver_over(can, state("jumpdrive/relay", "c"), "can:7")
        # g2 must publish its own first refusal of the pair (its memory is its own).
        assert [f["refusal"] for f in faults] == ["not-allowed", "not-allowed"]
        warns = [r for r in caplog.records if r.levelno == logging.WARNING
                 and "jumpdrive/relay" in r.getMessage()]
        assert len(warns) == 2
        assert g2.refused_counts == {"not-allowed": 1}
        g2.close()
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# The guard reads the arrival stamp through on_message, never a namespace subscriber.
# --------------------------------------------------------------------------- #
def test_guard_judges_arrival_stamp_from_on_message():
    """An arrival over a transport whose table is empty must be refused even though a namespace
    subscriber of the same name sees the value. Catches a guard that hangs off bus.subscribe
    (which never carries arrived_via) and so reads every arrival as native."""
    from composebus.peer.provenance import ActuationGuard
    bus = _bus()
    can = TableStub("can", actuation_allow=())
    bus.attach_connector(can, "global")
    bus.start(announce_time=False)
    try:
        g = ActuationGuard(bus)
        act = Actuator()
        g.protect("jumpdrive/relay", act)
        seen = []
        bus.subscribe("jumpdrive/relay", lambda n, new, old: seen.append(new))
        deliver_over(can, state("jumpdrive/relay", "on"), "")
        assert seen == ["on"]                      # the value did reach the bus
        assert act.calls == []
        assert [(r.reason, r.arrived_via) for r in g.refused] == [("not-allowed", "can")]
        # and a native local publish still fires (positive control)
        bus.publish_state("jumpdrive/relay", "local", source="panel")
        assert act.values == ["local"]
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# Unknown / unregistered transports, edge forms of arrived_via.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("arrived_via,reason", [
    ("ghost", "unknown-transport"),
    ("ghost:9", "unknown-transport"),
    (":edge-a", "unknown-transport"),        # empty transport id
    ("br1", "unknown-transport"),            # a BRIDGE id is not a transport
    ("hub:", "session-gone"),                # empty session id at an attached hub
    ("hub:nobody", "session-gone"),
    ("hub", "not-allowed"),                  # a hub arrival naming no session
])
def test_arrived_via_forms_are_never_read_as_safe(arrived_via, reason):
    from composebus.peer.hub import PeerHub
    from composebus.peer.provenance import ActuationGuard
    bus = _bus()
    hub = PeerHub(peer_id="hub", actuation_allow={"nobody": ["*"], "edge-a": ["*"]})
    bus.attach_connector(hub, "global")
    bus.attach_bridge("br1", lambda name: True)
    g = ActuationGuard(bus)
    act = Actuator()
    g.protect("jumpdrive/relay", act)
    hand_to_guard(bus, g, state("jumpdrive/relay", "on", arrived_via=arrived_via))
    assert act.calls == []
    assert [r.reason for r in g.refused] == [reason]


def test_legacy_mark_and_gw_do_not_override_an_allowed_arrival():
    """Case (1) applies first: an arrival over an allowing transport fires even if its data
    carries relayed and a gw naming nothing; one over a refusing transport is refused even if
    gw names an attached bridge that allows the name (gw is provenance only)."""
    from composebus.peer.provenance import ActuationGuard
    bus = _bus()
    ok = TableStub("ok", actuation_allow=["jumpdrive/*"])
    no = TableStub("no", actuation_allow=())
    bus.attach_connector(ok, "global")
    bus.attach_connector(no, "global")
    bus.attach_bridge("br1", lambda name: True)
    bus.start(announce_time=False)
    try:
        g = ActuationGuard(bus)
        act = Actuator()
        g.protect("jumpdrive/relay", act)
        deliver_over(ok, state("jumpdrive/relay", "a", gw="ghost", data={"relayed": True}))
        deliver_over(no, state("jumpdrive/relay", "b", gw="br1"))
        assert act.values == ["a"]
        assert [(r.reason, r.arrived_via, r.gw) for r in g.refused] == [("not-allowed", "no", "br1")]
    finally:
        bus.stop()


def test_a_raising_allows_never_fires_the_actuator():
    """Fail closed: a transport whose allows raises must not let input through, and the refusal
    is recorded (reason allows-error) and published like any other."""
    from composebus.peer.provenance import ActuationGuard

    class Boom(TableStub):
        def allows(self, name, peer_id=None):
            raise RuntimeError("table broken")

    bus = _bus()
    boom = Boom("boom")
    bus.attach_connector(boom, "global")
    bus.start(announce_time=False)
    try:
        g = ActuationGuard(bus)
        act = Actuator()
        g.protect("jumpdrive/relay", act)
        deliver_over(boom, state("jumpdrive/relay", "on"))
        assert act.calls == []
        assert [(r.reason, r.arrived_via) for r in g.refused] == [("allows-error", "boom")]
        assert g.refused_counts == {"allows-error": 1}
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# Record and fault event shape.
# --------------------------------------------------------------------------- #
def test_fault_event_shape_and_records_are_copies():
    from composebus.peer.provenance import ActuationGuard
    bus = _bus()
    can = TableStub("can", actuation_allow=())
    bus.attach_connector(can, "global")
    bus.start(announce_time=False)
    faults = _faults(bus)
    tape = []
    bus.on_message(lambda m: tape.append(m) if m.namespace == "_bus/fault" else None)
    try:
        g = ActuationGuard(bus)
        g.protect("jumpdrive/relay", Actuator())
        deliver_over(can, state("jumpdrive/relay", "on", source="panel", gw=""), "can:7")
        assert faults == [{"reason": "actuation-refused", "namespace": "jumpdrive/relay",
                           "refusal": "not-allowed", "source": "panel",
                           "arrived_via": "can:7", "gw": ""}]
        assert [m.type for m in tape] == [MessageType.EVENT]
        # read-only views: mutating what we were handed changes nothing
        g.refused.clear()
        g.refused_counts.clear()
        assert len(g.refused) == 1 and g.refused_counts == {"not-allowed": 1}
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# The operator table cannot be widened by aliasing or a bad type.
# --------------------------------------------------------------------------- #
def test_actuation_tables_do_not_alias_the_callers_objects():
    from composebus.peer.hub import PeerHub
    from composebus.peer.link import PeerLink
    lst = ["jumpdrive/s1"]
    link = PeerLink("127.0.0.1", 1, ["jumpdrive/*"], actuation_allow=lst, auto_reconnect=False)
    lst.append("*")
    assert link.allows("jumpdrive/relay") is False
    with pytest.raises(TypeError):
        link.set_actuation_allow("jumpdrive/*")
    assert link.allows("jumpdrive/relay") is False

    inner = ["jumpdrive/s1"]
    table = {"edge-a": inner}
    hub = PeerHub(peer_id="hub", actuation_allow=table)
    inner.append("*")
    table["edge-b"] = ["*"]
    assert dict(hub.actuation_allow) == {"edge-a": ("jumpdrive/s1",)}
    with pytest.raises((TypeError, AttributeError)):
        hub.actuation_allow["edge-c"] = ("*",)
    with pytest.raises(TypeError):
        hub.set_actuation_allow({"edge-a": "jumpdrive/*"})
    with pytest.raises(ValueError):
        hub.set_actuation_allow({"edge:a": ["jumpdrive/*"]})
    assert dict(hub.actuation_allow) == {"edge-a": ("jumpdrive/s1",)}
