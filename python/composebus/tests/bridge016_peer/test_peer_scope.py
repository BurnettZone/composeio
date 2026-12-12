"""Acceptance tests for the peer transport: what crosses a peer session, and what the far bus sees.

Covers REQ-PEER-EVENT-CARRIAGE, REQ-PEER-EVENT-SUBSCRIPTION-SCOPE, REQ-PEER-FORWARDED-TYPES,
REQ-PEER-INGRESS-GW, REQ-PEER-NO-ECHO-ACROSS-SESSION, REQ-PEER-SESSION-STAYS-INSIDE,
REQ-PEER-STATE-SNAPSHOT-ON-RECONNECT, REQ-PEER-COMMAND-NOT-IN-JOIN-SNAPSHOT,
REQ-PEER-LINK-DECLARATION, REQ-PEER-FRAME-CARRIES-TTL. Scenario ids are quoted in each docstring.
A real PeerHub on the master bus and PeerLinks on edge buses carry the messages.
"""

from __future__ import annotations

import time

from composebus.transport import BusMessage, MessageType

from peer_support import Tape, state, wait_until


def test_scen_event_crosses_both_ways(lab):
    """SCEN-PEER-EVENT-CROSSES-BOTH-WAYS: an event published on the master fires the edge
    subscriber with its type and data, with the source and the seq the master bus gave it. An
    event published on the edge fires the master subscriber. Each data dict is exactly as
    published, with no relayed, peer or replayed key."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"up_patterns": ["jumpdrive/*"]})
    master_tape = Tape(master)
    edge_tape = Tape(edge)
    edge_seen = []
    master_seen = []
    edge.subscribe_events("jumpdrive/alert", lambda n, t, d: edge_seen.append((t, d)))
    master.subscribe_events("jumpdrive/alert", lambda n, t, d: master_seen.append((t, d)))
    assert wait_until(lambda: link.is_connected)

    master.publish_event("jumpdrive/alert", "tripped", data={"n": 1}, source="sensor-1")
    assert wait_until(lambda: edge_seen)
    sent = [m for m in master_tape.snapshot()
            if m.type == MessageType.EVENT and m.event_type == "tripped" and not m.arrived_via][0]
    got = [m for m in edge_tape.arrivals("jumpdrive/alert") if m.event_type == "tripped"][0]
    assert edge_seen == [("tripped", {"n": 1})]
    assert got.source == "sensor-1"
    assert got.sequence == sent.sequence
    assert set(got.data) == {"n"}

    edge.publish_event("jumpdrive/alert", "reset", data={"n": 2}, source="panel")
    assert wait_until(lambda: master_seen)
    assert wait_until(lambda: ("reset", {"n": 2}) in master_seen)
    back = [m for m in master_tape.arrivals("jumpdrive/alert") if m.event_type == "reset"][0]
    assert back.source == "panel"
    assert set(back.data) == {"n"}


def test_scen_event_outside_scope_stays_home(lab):
    """SCEN-PEER-EVENT-OUTSIDE-SCOPE-STAYS-HOME: an event on other/alert, outside the scope
    jumpdrive/*, does not reach the edge. A sentinel event inside the scope, sent after it on the
    same ordered session, shows the first one was not on its way."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    master.publish_event("other/alert", "x", data={}, source="sensor-1")
    master.publish_event("jumpdrive/alert", "sentinel", data={}, source="sensor-1")

    assert wait_until(lambda: any(m.event_type == "sentinel" for m in tape.arrivals()))
    assert [m for m in tape.arrivals() if m.namespace == "other/alert"] == []


def test_scen_edge_events_and_up_patterns(lab):
    """SCEN-PEER-EDGE-EVENTS-AND-UP-PATTERNS: with the default up_patterns the master receives
    the edge's STATE only, and never its event or its _bus/fault. With up_patterns
    ["jumpdrive/*"] the master receives the jumpdrive/alert event and the STATE, and never the
    _bus/fault event."""

    def publish_three(edge):
        edge.publish_event("jumpdrive/alert", "a1", data={}, source="panel")
        edge.publish_event("_bus/fault", "fault", data={"reason": "x"}, source="panel")
        edge.publish_state("jumpdrive/s1", "s1a", source="panel")

    def run(tag, link_kw):
        master, hub = lab.master(bus_id=f"master-{tag}")
        edge, link = lab.edge(hub.port, ["jumpdrive/*"], link_kw=link_kw,
                              bus_id=f"edge-{tag}")
        tape = Tape(master)
        assert wait_until(lambda: link.is_connected)
        publish_three(edge)
        assert wait_until(lambda: any(m.namespace == "jumpdrive/s1"
                                      for m in tape.arrivals()))
        return {(m.namespace, m.type) for m in tape.arrivals()}

    default_seen = run("default", {})
    assert ("jumpdrive/s1", MessageType.STATE) in default_seen
    assert ("jumpdrive/alert", MessageType.EVENT) not in default_seen
    assert ("_bus/fault", MessageType.EVENT) not in default_seen

    listed_seen = run("listed", {"up_patterns": ["jumpdrive/*"]})
    assert ("jumpdrive/s1", MessageType.STATE) in listed_seen
    assert ("jumpdrive/alert", MessageType.EVENT) in listed_seen
    assert ("_bus/fault", MessageType.EVENT) not in listed_seen


def test_scen_other_types_stay_home(lab):
    """SCEN-PEER-OTHER-TYPES-STAY-HOME: with scope jumpdrive/* and _bus/*, the master's _bus/time
    tick and a HEARTBEAT do not cross; one STATE and one EVENT do. The edge receives the STATE
    and the EVENT and nothing else."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*", "_bus/*"])
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    master.send_message(BusMessage(namespace="_bus/time", type=MessageType.STATE,
                                   value=1234.5, source="master"))
    master.send_message(BusMessage(namespace="_bus/heartbeat", type=MessageType.HEARTBEAT,
                                   value={"node": "master"}, source="master"))
    master.publish_state("jumpdrive/s1", "s1", source="master")
    master.publish_event("jumpdrive/alert", "al", data={}, source="master")

    assert wait_until(lambda: any(m.event_type == "al" for m in tape.arrivals()))
    seen = [(m.namespace, m.type) for m in tape.arrivals()]
    assert seen == [("jumpdrive/s1", MessageType.STATE), ("jumpdrive/alert", MessageType.EVENT)]


def test_scen_ingress_source_and_arrival(lab):
    """SCEN-PEER-INGRESS-SOURCE-AND-ARRIVAL: the edge bus sees the master's source with no gw and
    arrived_via "edge". The master bus sees the edge's source with no gw and arrived_via
    "hub-0001-long:edge", the hub's peer_id kept whole. A bridged message reaches the edge with
    gw "br1". No source starts with "peer:" and no data dict holds relayed or peer."""
    master, hub = lab.master(hub_kw={"peer_id": "hub-0001-long"})
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    master_tape = Tape(master)
    edge_tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    master.publish_state("jumpdrive/s1", "42", source="sensor-1")
    edge.publish_state("jumpdrive/s1", "7", source="panel")
    master.forward(state("jumpdrive/s1", "bridged", source="bridge-1", gw="br1"),
                   "jumpdrive/s1")

    assert wait_until(lambda: any(m.value == "bridged" for m in edge_tape.arrivals())
                      and any(m.value == "7" for m in master_tape.arrivals()))
    at_edge = {m.value: m for m in edge_tape.arrivals("jumpdrive/s1")}
    assert at_edge["42"].source == "sensor-1"
    assert at_edge["42"].gw == ""
    assert at_edge["42"].arrived_via == "edge"
    assert at_edge["bridged"].gw == "br1"
    at_master = {m.value: m for m in master_tape.arrivals("jumpdrive/s1")}
    assert at_master["7"].source == "panel"
    assert at_master["7"].gw == ""
    assert at_master["7"].arrived_via == "hub-0001-long:edge"
    every = master_tape.snapshot() + edge_tape.snapshot()
    assert not any(m.source.startswith("peer:") for m in every)
    assert not any("relayed" in m.data or "peer" in m.data for m in every)


def test_scen_no_echo_but_bridged_passes(lab):
    """SCEN-PEER-NO-ECHO-BUT-BRIDGED-PASSES: a peer transport decides no-echo from the arrival
    stamp of the message it is handed, which names the session it arrived on. A message stamped
    with the arriving session is not sent back to that session: the hub, handed one stamped
    `hub:edge`, never sends it to the edge; the link, handed one stamped `edge`, returns False and
    nothing crosses. A copy republished on the edge bus carries no stamp, so it does cross back,
    once; and a native message with gw "br1" forwarded on the edge reaches the master once.

    Frames are counted where the hub reads them off the session (`_dispatch_incoming`), so the
    master bus's self-echo memory, which is not the no-echo mechanism, hides nothing here."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    edge_tape = Tape(edge)
    master_tape = Tape(master)
    crossed = []
    real_dispatch = hub._dispatch_incoming

    def counting_dispatch(fr):
        crossed.append(fr.get("val"))
        return real_dispatch(fr)

    hub._dispatch_incoming = counting_dispatch

    def republish(msg):
        if msg.arrived_via == "edge" and msg.value == "42":
            edge.send_message(msg)

    edge.on_message(republish)
    assert wait_until(lambda: link.is_connected)

    hub.send(state("jumpdrive/s1", "stamped-down", arrived_via="hub:edge"))
    hub.send(state("jumpdrive/s1", "plain-down"))
    assert wait_until(lambda: any(m.value == "plain-down" for m in edge_tape.arrivals()))
    assert link.send(state("jumpdrive/s1", "stamped-up", arrived_via="edge")) is False
    assert link.send(state("jumpdrive/s1", "plain-up")) is True
    assert wait_until(lambda: "plain-up" in crossed)

    master.publish_state("jumpdrive/s1", "42", source="sensor-1")
    assert wait_until(lambda: "42" in crossed)
    edge.forward(state("jumpdrive/s1", "br", source="edge-app", gw="br1"), "jumpdrive/s1")
    assert wait_until(lambda: any(m.value == "br" for m in master_tape.arrivals()))
    time.sleep(0.5)

    assert [m.value for m in edge_tape.arrivals("jumpdrive/s1")] == ["plain-down", "42"]
    assert "stamped-up" not in crossed
    assert crossed.count("42") == 1
    bridged = [m for m in master_tape.arrivals("jumpdrive/s1") if m.value == "br"]
    assert len(bridged) == 1
    assert bridged[0].gw == "br1"


def test_scen_no_session_traffic_on_the_bus(lab):
    """SCEN-PEER-NO-SESSION-TRAFFIC-ON-THE-BUS: across a connect, one reconnect and one fetch, the
    edge's all-messages subscriber sees only the master's STATE on jumpdrive/s1. No message it
    saw comes from a handshake, fetch or mirror frame, and none carries a session identifier."""
    master, hub = lab.master(hub_kw={"resolver": lambda uri: b"body"})
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    hub.sever_all()
    assert wait_until(lambda: link.reconnect_count == 1 and link.is_connected)
    link.fetch("jumpdrive/s1/body", timeout=2.0)

    master.publish_state("jumpdrive/s1", "one", source="master")
    assert wait_until(lambda: any(m.value == "one" for m in tape.snapshot()))

    seen = tape.snapshot()
    on_s1 = [m for m in seen if m.namespace == "jumpdrive/s1"]
    assert len(on_s1) == 1 and on_s1[0].value == "one"
    assert all(m.namespace == "jumpdrive/s1" for m in seen)
    assert all(m.type == MessageType.STATE for m in seen)
    assert all(m.gw == "" for m in seen)
    assert all("peer_id" not in m.data and "session" not in m.data for m in seen)


def test_scen_join_snapshot_has_no_command(lab):
    """SCEN-PEER-JOIN-SNAPSHOT-HAS-NO-COMMAND: an edge that joins sees jumpdrive/s1 with its
    value in the mirror, and does not see the declared command jumpdrive/print in the join
    snapshot."""
    master, hub = lab.master()
    master.declare_command("jumpdrive/print")
    master.publish_state("jumpdrive/s1", "v1", source="master")
    master.publish_state("jumpdrive/print", "go", source="master")

    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    assert wait_until(lambda: link.is_connected)

    assert "jumpdrive/s1" in link.mirror.namespaces()
    assert link.mirror.get("jumpdrive/s1") == "v1"
    assert "jumpdrive/print" not in link.mirror.namespaces()


def test_scen_state_present_at_crosses(lab):
    """SCEN-PEER-STATE-PRESENT-AT-CROSSES: with the link declared clock_shared True, a STATE with
    present_at crosses from the hub to the edge with the same present_at. The link declares
    carries_present_at True and clock_shared True."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"clock_shared": True})
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    present = master.bus_time() + 5.0
    master.send_message(state("jumpdrive/s1", "pa", source="master", present_at=present))

    assert wait_until(lambda: any(m.value == "pa" for m in tape.arrivals()))
    got = [m for m in tape.arrivals("jumpdrive/s1") if m.value == "pa"][0]
    assert got.present_at == present
    decl = link.profile.link
    assert decl.carries_present_at is True
    assert decl.clock_shared is True


def test_scen_present_at_with_clock_shared_unknown(lab):
    """SCEN-PEER-PRESENT-AT-WITH-CLOCK-SHARED-UNKNOWN: with the default clock_shared None, the
    edge's subscriber gets the STATE with present_at removed and acts on it as now. The link
    counts present_at_degraded once; the STATE without present_at is not counted. The link
    declares carries_present_at True and clock_shared None."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    values = []
    edge.subscribe("jumpdrive/s1", lambda n, new, old: values.append(new))
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    master.send_message(state("jumpdrive/s1", "late", source="master",
                              present_at=master.bus_time() + 5.0))
    master.send_message(state("jumpdrive/s1", "plain", source="master"))

    assert wait_until(lambda: "plain" in values)
    late = [m for m in tape.arrivals("jumpdrive/s1") if m.value == "late"][0]
    assert late.present_at is None
    assert values == ["late", "plain"]
    assert link.present_at_degraded == 1
    decl = link.profile.link
    assert decl.carries_present_at is True
    assert decl.clock_shared is None


def test_scen_command_ttl_crosses(lab):
    """SCEN-PEER-COMMAND-TTL-CROSSES: the frame the hub writes for a command carries ttl_ms. The
    edge's subscriber receives the command with ttl_ms, greater than 0 and at most 30000, and the
    jumpdrive/s1 STATE with none. The frame is read raw from a hand-written edge, since a
    PeerLink does not show its frames."""
    master, hub = lab.master()
    master.declare_command("jumpdrive/print", expiry_s=30)

    from peer_support import RawEdge, VERSION_KEY, COMPOSEBUS_VERSION
    raw = RawEdge(hub.port, {"ch": "hello", "token": "", "subs": ["jumpdrive/*"],
                             "peer_id": "raw-edge", VERSION_KEY: COMPOSEBUS_VERSION})
    try:
        handshake = raw.read_for(1.0)
        assert any(f.get("ch") == "hello_ok" for f in handshake)
        master.send_message(state("jumpdrive/print", "go", source="master", ttl_ms=30000))
        master.publish_state("jumpdrive/s1", "s1", source="master")
        frames = raw.read_for(1.0)
    finally:
        raw.close()
    command_frames = [f for f in frames if f.get("ns") == "jumpdrive/print"]
    assert command_frames and "ttl_ms" in command_frames[0]
    assert 0 < command_frames[0]["ttl_ms"] <= 30000
    s1_frames = [f for f in frames if f.get("ns") == "jumpdrive/s1"]
    assert s1_frames and "ttl_ms" not in s1_frames[0]

    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    edge.declare_command("jumpdrive/print")
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)
    master.send_message(state("jumpdrive/print", "go2", source="master", ttl_ms=30000))
    master.publish_state("jumpdrive/s1", "s2", source="master")
    assert wait_until(lambda: any(m.namespace == "jumpdrive/s1" for m in tape.arrivals()))
    command = [m for m in tape.arrivals("jumpdrive/print") if m.value == "go2"][0]
    assert command.ttl_ms is not None and 0 < command.ttl_ms <= 30000
    s1 = [m for m in tape.arrivals("jumpdrive/s1") if m.value == "s2"][0]
    assert s1.ttl_ms is None
