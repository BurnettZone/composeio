"""Acceptance tests for the peer transport: the actuation guard with input over a real peer segment.

A PeerHub on the master bus and PeerLinks on edge buses carry the messages, so arrived_via is
stamped by the bus from the session (`edge`, `hub:edge-a`). Covers REQ-PEER-ACTUATION-GUARD-
CROSS-HOST, REQ-PEER-ACTUATION-GUARD-READS-RELAYED, REQ-PEER-GUARD-REFUSAL-RECORD and
REQ-PEER-HUB-SESSION-PEER-ID. Scenario ids are quoted in each docstring.
"""

from __future__ import annotations

from peer_support import (Actuator, GuardPause, Tape, hand_to_guard, refusal_rows,
                          state, wait_until)


def test_scen_guard_arrived_via_attached_peer_link(lab):
    """SCEN-PEER-GUARD-ARRIVED-VIA-ATTACHED-PEER-LINK: the guard finds "edge" among the transports
    attached to its bus, a PeerLink with a bridge profile. jumpdrive/relay is in its
    actuation_allow, so "on" fires as native input would. other/relay is not, although its
    subscriptions cover it, so "on" is refused not-allowed and the actuator does not fire."""
    from composebus.peer.provenance import ActuationGuard

    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*", "other/*"],
                          link_kw={"actuation_allow": ["jumpdrive/*"]})
    assert link.profile.is_bridge is True
    guard = ActuationGuard(edge)
    act_j = Actuator()
    act_o = Actuator()
    guard.protect("jumpdrive/relay", act_j)
    guard.protect("other/relay", act_o)
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    master.publish_state("jumpdrive/relay", "on", source="panel")
    master.publish_state("other/relay", "on", source="panel")

    assert wait_until(lambda: refusal_rows(guard) and act_j.values)
    assert act_j.values == ["on"]
    assert act_o.values == []
    assert refusal_rows(guard) == [("not-allowed", "other/relay", "panel", "edge", "")]
    arrived = [m.arrived_via for m in tape.arrivals("jumpdrive/relay")]
    assert arrived == ["edge"]


def test_scen_guard_gw_and_arrived_via_both_set(lab):
    """SCEN-PEER-GUARD-GW-AND-ARRIVED-VIA-BOTH-SET: a copy with gw "far1" (unattached on this
    bus) and arrived_via "edge" is judged by the link, which allows jumpdrive/relay, so it fires.
    A copy with gw "br1" (attached and allowing other/relay) and arrived_via "edge" is refused
    not-allowed, since the link's table does not allow other/relay and br1 is not consulted.

    The spec gives this link subscriptions ["jumpdrive/*"]; the second message must cross the
    link, so the scope here is ["jumpdrive/*", "other/*"]. The scope is data scope and does not
    change the decision (REQ-PEER-EVENT-SUBSCRIPTION-SCOPE)."""
    from composebus.peer.provenance import ActuationGuard

    master, hub = lab.master()
    master.attach_bridge("far1", lambda name: True)
    edge, link = lab.edge(hub.port, ["jumpdrive/*", "other/*"],
                          link_kw={"actuation_allow": ["jumpdrive/*"]})
    edge.attach_bridge("br1", lambda name: name == "other/relay")
    guard = ActuationGuard(edge)
    act_j = Actuator()
    act_o = Actuator()
    guard.protect("jumpdrive/relay", act_j)
    guard.protect("other/relay", act_o)
    assert wait_until(lambda: link.is_connected)

    master.forward(state("jumpdrive/relay", "on", source="panel", gw="far1"), "jumpdrive/relay")
    master.forward(state("other/relay", "on", source="panel", gw="br1"), "other/relay")

    assert wait_until(lambda: refusal_rows(guard) and act_j.values)
    assert act_j.values == ["on"]
    assert act_o.values == []
    assert refusal_rows(guard) == [
        ("not-allowed", "other/relay", "panel", "edge", "br1"),
    ]


def test_scen_guard_at_a_hub_with_two_sessions(lab):
    """SCEN-PEER-GUARD-AT-A-HUB-WITH-TWO-SESSIONS: the hub's entry for edge-a matches jumpdrive/
    relay, so "on" arrives as hub:edge-a and fires. The entry for edge-b does not match, though
    its up_patterns cover the name, so "on2" (hub:edge-b) is refused. "on3" with arrived_via
    "hub" names no session, so it is refused. Each is not-allowed. The hub's allows answers True,
    False and False."""
    from composebus.peer.provenance import ActuationGuard

    master, hub = lab.master(hub_kw={"actuation_allow": {
        "edge-a": ["jumpdrive/*"], "edge-b": ["other/*"]}})
    guard = ActuationGuard(master)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    tape = Tape(master)
    up = ["jumpdrive/*", "other/*"]
    ea_bus, ea = lab.edge(hub.port, up, link_kw={"peer_id": "edge-a", "up_patterns": up},
                          bus_id="edge-a")
    eb_bus, eb = lab.edge(hub.port, up, link_kw={"peer_id": "edge-b", "up_patterns": up},
                          bus_id="edge-b")
    assert wait_until(lambda: ea.is_connected and eb.is_connected)

    ea_bus.publish_state("jumpdrive/relay", "on", source="panel")
    assert wait_until(lambda: act.values == ["on"])
    eb_bus.publish_state("jumpdrive/relay", "on2", source="panel")
    assert wait_until(lambda: len(guard.refused) == 1)
    hand_to_guard(master, guard, state("jumpdrive/relay", "on3", source="panel",
                                       arrived_via="hub"))

    assert act.values == ["on"]
    assert refusal_rows(guard) == [
        ("not-allowed", "jumpdrive/relay", "panel", "hub:edge-b", ""),
        ("not-allowed", "jumpdrive/relay", "panel", "hub", ""),
    ]
    arrivals = {m.value: m.arrived_via for m in tape.arrivals("jumpdrive/relay")}
    assert arrivals["on"] == "hub:edge-a"
    assert arrivals["on2"] == "hub:edge-b"
    assert hub.allows("jumpdrive/relay", "edge-a") is True
    assert hub.allows("jumpdrive/relay", "edge-b") is False
    assert hub.allows("jumpdrive/relay") is False


def test_scen_guard_command_namespace(lab):
    """SCEN-PEER-GUARD-COMMAND-NAMESPACE: a command, a STATE on jumpdrive/print, is refused
    not-allowed while the link's table lacks it, and fires after set_actuation_allow widens the
    table. An EVENT on jumpdrive/print is not guarded and reaches the subscriber. A command is a
    STATE recognised by its namespace's declaration; there is no COMMAND message type."""
    from composebus.peer.provenance import ActuationGuard

    master, hub = lab.master()
    master.declare_command("jumpdrive/print")
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"actuation_allow": ["jumpdrive/relay"]})
    edge.declare_command("jumpdrive/print")
    guard = ActuationGuard(edge)
    act = Actuator()
    guard.protect("jumpdrive/print", act)
    events = []
    edge.subscribe_events("jumpdrive/print", lambda n, t, d: events.append((t, d)))
    assert wait_until(lambda: link.is_connected)

    master.publish_state("jumpdrive/print", "cmd1", source="panel")
    assert wait_until(lambda: len(guard.refused) == 1)
    link.set_actuation_allow(["jumpdrive/*"])
    master.publish_state("jumpdrive/print", "cmd2", source="panel")
    assert wait_until(lambda: act.values == ["cmd2"])
    master.publish_event("jumpdrive/print", "ev1", data={"x": 1}, source="panel")
    assert wait_until(lambda: events)

    assert refusal_rows(guard) == [("not-allowed", "jumpdrive/print", "panel", "edge", "")]
    assert act.values == ["cmd2"]
    assert events == [("ev1", {"x": 1})]


def test_scen_guard_edge_declaring_every_pattern(lab):
    """SCEN-PEER-GUARD-EDGE-DECLARING-EVERY-PATTERN: an edge whose hello declares up_patterns and
    subscriptions ["*"] widens nothing. With the default hub table both writes are refused
    not-allowed and both reach the subscribers. With the rebuilt table jumpdrive/relay fires and
    other/relay is refused. The hub's table reads the same before and after each session."""
    from composebus.peer.provenance import ActuationGuard

    def run(hub_kw, expected_table):
        master, hub = lab.master(hub_kw=hub_kw, bus_id=f"master-{len(lab._buses)}")
        guard = ActuationGuard(master)
        act_relay = Actuator()
        act_other = Actuator()
        guard.protect("jumpdrive/relay", act_relay)
        guard.protect("other/relay", act_other)
        seen = {"jumpdrive/relay": [], "other/relay": []}
        for name in seen:
            master.subscribe(name, lambda n, new, old, name=name: seen[name].append(new))

        def table():
            return {k: list(v) for k, v in dict(hub.actuation_allow).items()}

        before = table()
        edge, link = lab.edge(hub.port, ["*"],
                              link_kw={"peer_id": "edge-a", "up_patterns": ["*"]},
                              bus_id=f"edge-a-{len(lab._buses)}")
        assert wait_until(lambda: link.is_connected)
        edge.publish_state("jumpdrive/relay", "on", source="panel")
        edge.publish_state("other/relay", "on", source="panel")
        assert wait_until(lambda: len(guard.refused) + len(act_relay.calls) == 2)
        assert wait_until(lambda: seen["jumpdrive/relay"] and seen["other/relay"])
        after = table()
        assert before == after == expected_table
        return guard, act_relay, act_other, seen

    guard, act_relay, act_other, seen = run({}, {})
    assert refusal_rows(guard) == [
        ("not-allowed", "jumpdrive/relay", "panel", "hub:edge-a", ""),
        ("not-allowed", "other/relay", "panel", "hub:edge-a", ""),
    ]
    assert act_relay.calls == [] and act_other.calls == []
    assert seen["jumpdrive/relay"] == ["on"] and seen["other/relay"] == ["on"]

    guard, act_relay, act_other, seen = run(
        {"actuation_allow": {"edge-a": ["jumpdrive/*"]}}, {"edge-a": ["jumpdrive/*"]})
    assert act_relay.values == ["on"]
    assert refusal_rows(guard) == [
        ("not-allowed", "other/relay", "panel", "hub:edge-a", ""),
    ]


def test_scen_guard_link_subscription_widened_at_run_time(lab):
    """SCEN-PEER-GUARD-LINK-SUBSCRIPTION-WIDENED-AT-RUN-TIME: subscribe_pattern widens the data
    scope, so "on" reaches the edge with arrived_via "edge" and is refused not-allowed, since
    the subscription is not consent. After set_actuation_allow widens the table, "on2" fires."""
    from composebus.peer.provenance import ActuationGuard

    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/s1"],
                          link_kw={"actuation_allow": ["jumpdrive/s1"]})
    guard = ActuationGuard(edge)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    # A value held on the master before the widening: the hub's answer to the widening carries
    # it in its index, which the edge must keep in its mirror only, never put on its bus (where
    # the guard would read it as a native publish and fire).
    master.publish_state("jumpdrive/relay", "preset", source="panel")
    link.subscribe_pattern("jumpdrive/*")
    assert link.resolve_state("jumpdrive/relay").value == "preset"
    master.publish_state("jumpdrive/relay", "on", source="panel")
    assert wait_until(lambda: len(guard.refused) == 1)
    link.set_actuation_allow(["jumpdrive/*"])
    master.publish_state("jumpdrive/relay", "on2", source="panel")
    assert wait_until(lambda: act.values == ["on2"])

    assert refusal_rows(guard) == [("not-allowed", "jumpdrive/relay", "panel", "edge", "")]
    assert [m.arrived_via for m in tape.arrivals("jumpdrive/relay")] == ["edge", "edge"]


def test_scen_guard_session_dropped_during_a_delivery(lab):
    """SCEN-PEER-GUARD-SESSION-DROPPED-DURING-A-DELIVERY: the hub severs edge-a's session while
    its message is at the guard, so "on" is refused session-gone and not not-allowed. After edge-a
    reconnects under the same peer_id, "on2" arrives as hub:edge-a and fires."""
    from composebus.peer.provenance import ActuationGuard

    master, hub = lab.master(hub_kw={"actuation_allow": {"edge-a": ["jumpdrive/*"]}})
    guard = ActuationGuard(master)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    tape = Tape(master)
    pause = GuardPause(master)
    # A slow reconnect keeps edge-a down while the guard decides.
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"peer_id": "edge-a", "backoff_initial": 2.0, "jitter": 0.0})
    assert wait_until(lambda: link.is_connected)

    pause.arm()
    edge.publish_state("jumpdrive/relay", "on", source="panel")
    assert pause.reached.wait(5.0), "the message never reached the guard"
    hub.sever_all()
    assert wait_until(lambda: hub.session_count == 0)
    pause.release()

    assert wait_until(lambda: refusal_rows(guard))
    assert refusal_rows(guard) == [
        ("session-gone", "jumpdrive/relay", "panel", "hub:edge-a", ""),
    ]
    assert wait_until(lambda: link.is_connected and hub.session_count == 1, timeout=15.0)

    edge.publish_state("jumpdrive/relay", "on2", source="panel")
    assert wait_until(lambda: act.values == ["on2"])
    assert act.values == ["on2"]
    assert guard.refused_counts.get("session-gone") == 1
    assert guard.refused_counts.get("not-allowed", 0) == 0
    arrivals = {m.value: m.arrived_via for m in tape.arrivals("jumpdrive/relay")}
    assert arrivals["on2"] == "hub:edge-a"


def test_scen_guard_state_over_peer_link(lab):
    """SCEN-PEER-GUARD-STATE-OVER-PEER-LINK: a state from the master arrives over the link with
    arrived_via "edge" and is_relayed False. The link's table allows jumpdrive/relay, so "on"
    fires as native input would and no refusal is recorded."""
    from composebus.peer.provenance import ActuationGuard
    from composebus.transport import is_relayed

    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"actuation_allow": ["jumpdrive/relay"]})
    guard = ActuationGuard(edge)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    master.publish_state("jumpdrive/relay", "on", source="panel")
    assert wait_until(lambda: act.values == ["on"])

    arrivals = tape.arrivals("jumpdrive/relay")
    assert [m.arrived_via for m in arrivals] == ["edge"]
    assert is_relayed(arrivals[0]) is False
    assert guard.refused == []
