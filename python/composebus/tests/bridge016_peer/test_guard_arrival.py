"""Acceptance tests for the peer transport: the actuation guard on a bus, without sockets.

Covers REQ-PEER-ACTUATION-GUARD-READS-RELAYED, REQ-PEER-ACTUATION-GUARD-CROSS-HOST,
REQ-PEER-GUARD-REFUSAL-RECORD, REQ-PEER-GUARD-CONSENT-REPORT and REQ-PEER-GUARD-FAULT-EVENT
(IF-ACTUATION-GUARD). Scenario ids are quoted in each docstring. Names the peer transport adds are
imported inside each test body.
"""

from __future__ import annotations

import logging
import threading
import time

from peer_support import (Actuator, GuardPause, Stub, TableStub, Tape,
                          deliver_over, event, hand_to_guard, legacy_marked,
                          refusal_rows, state)

REFUSAL_REASONS = ("unknown-transport", "session-gone", "not-allowed", "no-route",
                   "legacy-mark")


def test_scen_arrived_via_can_7_at_a_guard(make_bus):
    """SCEN-ARRIVED-VIA-CAN-7-AT-A-GUARD: `can` is the part before the first ':' of arrived_via
    "can:7" and is judged by the attached CAN transport's table; "uart:0" names no attached
    transport, so it is refused `unknown-transport`."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    can = TableStub("can", actuation_allow=["throttle/left"], bridge_profile=True)
    bus.attach_connector(can, "global")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("throttle/left", act)
    bus.start(announce_time=False)

    deliver_over(can, state("throttle/left", "on-1", source="panel"), arrived_via="can:7")
    hand_to_guard(bus, guard, state("throttle/left", "on-2", source="panel",
                                    arrived_via="uart:0"))

    assert act.values == ["on-1"]
    assert refusal_rows(guard) == [
        ("unknown-transport", "throttle/left", "panel", "uart:0", ""),
    ]


def test_scen_guard_arrived_via_not_attached(make_bus):
    """SCEN-PEER-GUARD-ARRIVED-VIA-NOT-ATTACHED: arrived_via "ghost" names no transport on the
    bus, so the guard refuses `unknown-transport` (unknown is never read as safe) and the
    actuator does not fire."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    bus.start(announce_time=False)

    hand_to_guard(bus, guard, state("jumpdrive/relay", "on", source="panel",
                                    arrived_via="ghost"))

    assert act.calls == []
    assert refusal_rows(guard) == [
        ("unknown-transport", "jumpdrive/relay", "panel", "ghost", ""),
    ]


def test_scen_guard_gw_of_unattached_bridge(make_bus):
    """SCEN-PEER-GUARD-GW-OF-UNATTACHED-BRIDGE: gw "ghost" names no attached bridge and gw "br1"
    names a bridge detached before the second message, so both are refused `no-route`."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    bus.attach_bridge("br1", lambda name: name == "jumpdrive/relay")
    bus.start(announce_time=False)

    bus.forward(state("jumpdrive/relay", "on", source="panel", gw="ghost"), "jumpdrive/relay")
    bus.detach_bridge("br1")
    bus.forward(state("jumpdrive/relay", "off", source="panel", gw="br1"), "jumpdrive/relay")

    assert act.calls == []
    rows = refusal_rows(guard)
    assert [r[0] for r in rows] == ["no-route", "no-route"]
    assert [(r[1], r[2]) for r in rows] == [("jumpdrive/relay", "panel")] * 2


def test_scen_guard_refuses_gw_and_honours_opt_in(make_bus):
    """SCEN-PEER-GUARD-REFUSES-GW-AND-HONOURS-OPT-IN: relayed control actuates only when an
    attached bridge's route allows it. br1 (allows jumpdrive/s1 only) is refused for "on"; the
    event is not guarded; br2 (allows jumpdrive/relay) makes "off" fire; a local publish fires;
    the legacy mark is refused although br2 allows the name."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    bus.attach_bridge("br1", lambda name: name == "jumpdrive/s1")
    bus.start(announce_time=False)
    events = []
    bus.subscribe_events("jumpdrive/relay", lambda n, t, d: events.append((t, d)))

    bus.forward(state("jumpdrive/relay", "on", source="panel", gw="br1"), "jumpdrive/relay")
    bus.forward(event("jumpdrive/relay", "ev", data={"k": 1}, source="panel", gw="br1"),
                "jumpdrive/relay")
    bus.attach_bridge("br2", lambda name: name == "jumpdrive/relay")
    bus.forward(state("jumpdrive/relay", "off", source="panel", gw="br2"), "jumpdrive/relay")
    bus.publish_state("jumpdrive/relay", "local", source="panel")
    bus.send_message(legacy_marked("jumpdrive/relay", "legacy", source="panel"))

    assert act.values == ["off", "local"]
    rows = refusal_rows(guard)
    assert [r[0] for r in rows] == ["not-allowed", "legacy-mark"]
    assert [(r[1], r[2]) for r in rows] == [("jumpdrive/relay", "panel")] * 2
    assert events == [("ev", {"k": 1})]


def test_scen_guard_bridge_attached_during_a_delivery(make_bus):
    """SCEN-PEER-GUARD-BRIDGE-ATTACHED-DURING-A-DELIVERY: a delivery paused after the guard read
    the registry does not see a bridge attached meanwhile ("on" is refused no-route, since its
    snapshot names no br2); attach_bridge returns without waiting for the paused delivery; the
    next delivery, after the attach, fires."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    bus.start(announce_time=False)
    pause = GuardPause(bus)

    pause.arm()
    delivery = threading.Thread(
        target=bus.forward,
        args=(state("jumpdrive/relay", "on", source="panel", gw="br2"), "jumpdrive/relay"),
        daemon=True)
    delivery.start()
    assert pause.reached.wait(5.0), "the delivery never reached the guard's registry read"

    started = time.monotonic()
    bus.attach_bridge("br2", lambda name: name == "jumpdrive/relay")
    assert time.monotonic() - started < 2.0, "attach_bridge waited for the paused delivery"

    pause.release()
    delivery.join(5.0)
    assert not delivery.is_alive()

    bus.forward(state("jumpdrive/relay", "on2", source="panel", gw="br2"), "jumpdrive/relay")

    rows = refusal_rows(guard)
    assert [r[0] for r in rows] == ["no-route"]
    assert act.values == ["on2"]


def test_scen_guard_protect_under_a_wildcard_route(make_bus, caplog):
    """SCEN-PEER-GUARD-PROTECT-UNDER-A-WILDCARD-ROUTE: protect() returns every consent that
    allows the name, as Consent(kind, id, peer_id, pattern), logs each at info level, and warns
    for each wildcard entry that covers it; a later bridge is reported by the next protect()."""
    from composebus.peer.provenance import ActuationGuard, Consent

    bus = make_bus("edge")
    can = TableStub("can", actuation_allow=["jumpdrive/*"])
    bus.attach_connector(can, "global")
    bus.attach_bridge("br1", lambda name: True, routes=lambda: ("*", "jumpdrive/relay"))
    bus.start(announce_time=False)
    guard = ActuationGuard(bus)
    act = Actuator()

    with caplog.at_level(logging.INFO):
        first = guard.protect("jumpdrive/relay", act)
    expected = [Consent("bridge", "br1", None, "*"),
                Consent("bridge", "br1", None, "jumpdrive/relay"),
                Consent("transport", "can", None, "jumpdrive/*")]
    assert len(first) == 3
    assert all(c in first for c in expected)
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) >= 3
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("br1" in w and "*" in w for w in warnings)
    assert any("can" in w and "jumpdrive/*" in w for w in warnings)

    bus.attach_bridge("br2", lambda name: name.startswith("jumpdrive/"),
                      routes=lambda: ("jumpdrive/*",))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        second = guard.protect("other/relay", act)
    assert len(second) == 1
    assert second[0] == Consent("bridge", "br1", None, "*")
    assert any("br1" in r.getMessage() and "*" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)


def test_scen_guard_refusals_of_each_reason(make_bus, caplog):
    """SCEN-PEER-GUARD-REFUSALS-OF-EACH-REASON: one refusal of each reason, in order, then 300
    more over "can". The record holds the last 256; refused_counts reads 302 not-allowed; one
    warning per (namespace, reason) pair."""
    from composebus.peer.hub import PeerHub
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    can = TableStub("can")
    bus.attach_connector(can, "global")
    hub = PeerHub(peer_id="hub", actuation_allow={"edge-a": ["jumpdrive/*"]})
    bus.attach_connector(hub, "global")
    bus.attach_bridge("br1", lambda name: name == "jumpdrive/s1")
    bus.start(announce_time=False)

    with caplog.at_level(logging.WARNING):
        deliver_over(can, state("jumpdrive/relay", "c1", source="panel"), arrived_via="can:7")
        bus.forward(state("jumpdrive/relay", "g1", source="panel", gw="ghost"), "jumpdrive/relay")
        bus.forward(state("jumpdrive/relay", "g2", source="panel", gw="br1"), "jumpdrive/relay")
        bus.send_message(legacy_marked("jumpdrive/relay", "l1", source="panel"))
        hand_to_guard(bus, guard, state("jumpdrive/relay", "s1", source="panel",
                                        arrived_via="hub:edge-a"))
        hand_to_guard(bus, guard, state("jumpdrive/relay", "u1", source="panel",
                                        arrived_via="uart:0"))

        assert refusal_rows(guard) == [
            ("not-allowed", "jumpdrive/relay", "panel", "can:7", ""),
            ("no-route", "jumpdrive/relay", "panel", "", "ghost"),
            ("not-allowed", "jumpdrive/relay", "panel", "", "br1"),
            ("legacy-mark", "jumpdrive/relay", "panel", "", ""),
            ("session-gone", "jumpdrive/relay", "panel", "hub:edge-a", ""),
            ("unknown-transport", "jumpdrive/relay", "panel", "uart:0", ""),
        ]

        for i in range(300):
            deliver_over(can, state("jumpdrive/relay", f"m{i}", source="panel"),
                         arrived_via="can:7")

    rows = refusal_rows(guard)
    assert len(guard.refused) == 256
    assert rows[0][0] == "not-allowed" and rows[0][3] == "can:7"
    assert not any(r[0] == "legacy-mark" for r in rows)
    counts = guard.refused_counts
    assert counts["not-allowed"] == 302
    assert counts["no-route"] == 1
    assert counts["legacy-mark"] == 1
    assert counts["session-gone"] == 1
    assert counts["unknown-transport"] == 1
    assert act.calls == []

    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING and "jumpdrive/relay" in r.getMessage()]
    hits = [reason for reason in REFUSAL_REASONS
            for w in warnings if reason in w]
    assert sorted(hits) == sorted(REFUSAL_REASONS), warnings


def test_scen_guard_fault_event_for_repeated_refusals(make_bus):
    """SCEN-PEER-GUARD-FAULT-EVENT-FOR-REPEATED-REFUSALS: three refusals of one pair and one of
    another publish exactly two `_bus/fault` events with reason actuation-refused, one per
    (namespace, reason) pair; the counts read not-allowed 3 and legacy-mark 1; the actuator
    never fires."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    can = TableStub("can")
    bus.attach_connector(can, "global")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    faults = []
    bus.subscribe_events("_bus/fault", lambda n, t, d: faults.append(d))
    bus.start(announce_time=False)

    for i in range(3):
        deliver_over(can, state("jumpdrive/relay", f"x{i}", source="panel"),
                     arrived_via="can:7")
    bus.send_message(legacy_marked("jumpdrive/relay", "y", source="panel"))

    refusals = [d for d in faults if d.get("reason") == "actuation-refused"]
    assert len(refusals) == 2
    assert refusals[0]["namespace"] == "jumpdrive/relay"
    assert refusals[0]["refusal"] == "not-allowed"
    assert refusals[0]["arrived_via"] == "can:7"
    assert refusals[1]["refusal"] == "legacy-mark"
    counts = guard.refused_counts
    assert counts["not-allowed"] == 3
    assert counts["legacy-mark"] == 1
    assert act.calls == []


def test_scen_guard_input_over_an_unmigrated_transport(make_bus):
    """SCEN-PEER-GUARD-INPUT-OVER-AN-UNMIGRATED-TRANSPORT: an unmigrated transport ("ws") and a
    plug-in host transport ("plugin-p1") deliver STATEs that are stamped with their ids and
    refused `not-allowed` (the base allows is False); a local publish fires. The negative control
    is a plain local publish, which arrives with arrived_via "" and fires as native."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    ws = Stub("ws")
    plugin = Stub("plugin-p1")
    bus.attach_connector(ws, "global")
    bus.attach_connector(plugin, "global")
    guard = ActuationGuard(bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    seen = []
    bus.subscribe("jumpdrive/relay", lambda n, new, old: seen.append(new))
    tape = Tape(bus)
    bus.start(announce_time=False)

    deliver_over(ws, state("jumpdrive/relay", "on-ws", source="panel"))
    bus.publish_entry(state("jumpdrive/relay", "on-plugin", source="panel"), "plugin-p1")
    bus.publish_state("jumpdrive/relay", "local", source="panel")

    assert seen == ["on-ws", "on-plugin", "local"]
    arrived = {m.value: m.arrived_via for m in tape.snapshot()
               if m.namespace == "jumpdrive/relay"}
    assert arrived["on-ws"] == "ws"
    assert arrived["on-plugin"] == "plugin-p1"
    assert arrived["local"] == ""
    assert act.values == ["local"]
    assert [(r[0], r[3]) for r in refusal_rows(guard)] == [
        ("not-allowed", "ws"), ("not-allowed", "plugin-p1"),
    ]

    neg_bus = make_bus("edge-neg")
    neg_guard = ActuationGuard(neg_bus)
    neg_act = Actuator()
    neg_guard.protect("jumpdrive/relay", neg_act)
    neg_tape = Tape(neg_bus)
    neg_bus.start(announce_time=False)
    neg_bus.publish_state("jumpdrive/relay", "on-ws", source="panel")
    neg_bus.publish_state("jumpdrive/relay", "on-plugin", source="panel")
    assert neg_act.values == ["on-ws", "on-plugin"]
    assert [m.arrived_via for m in neg_tape.snapshot()
            if m.namespace == "jumpdrive/relay"] == ["", ""]
