"""Regression tests from an independent review: the peer segment over real sockets. Run-time
widening of a link's scope (REQ-PEER-ACTUATION-GUARD-CROSS-HOST), no-echo by arrival stamp
(REQ-PEER-NO-ECHO-ACROSS-SESSION), ingress, and the index paths that could put a far value on the
bus unstamped."""

from __future__ import annotations

import threading
import time

from composebus.transport import BusMessage, MessageType
from peer_support import (Actuator, RawHub, Tape, send_frame, state, wait_until,
                          wire_frame_of)


# --------------------------------------------------------------------------- #
# Widening at run time grants no consent, under a race.
# --------------------------------------------------------------------------- #
def test_widening_race_never_slips_a_write_through(lab):
    from composebus.peer.provenance import ActuationGuard
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/s1"],
                          link_kw={"actuation_allow": ["jumpdrive/s1"]})
    guard = ActuationGuard(edge)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    guard.protect("other/relay", act)
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)

    stop = threading.Event()

    def widen():
        for i, pat in enumerate(["jumpdrive/*", "other/*", "x/*", "y/*", "z/*", "*"]):
            link.subscribe_pattern(pat)
            time.sleep(0.01)
        stop.set()

    t = threading.Thread(target=widen)
    t.start()
    n = 0
    while not stop.is_set() or n < 200:
        master.publish_state("jumpdrive/relay", f"v{n}", source="panel")
        master.publish_state("other/relay", f"o{n}", source="panel")
        n += 1
        if n > 2000:
            break
    t.join(5)
    arrived = lambda: [m for m in tape.arrivals() if m.namespace in ("jumpdrive/relay", "other/relay")]
    assert wait_until(lambda: len(arrived()) > 0)      # negative control: writes DID arrive
    time.sleep(1.0)
    assert act.calls == []
    assert guard.refused_counts == {"not-allowed": len(arrived())}
    assert all(m.arrived_via == "edge" for m in arrived())


def test_widened_index_is_mirror_only_never_a_native_publish(lab):
    """The hub answers a widening with the index of newly covered names. A protected name with
    a held value on the master must not reach the edge bus as a native (unstamped) publish."""
    from composebus.peer.provenance import ActuationGuard
    master, hub = lab.master()
    master.publish_state("jumpdrive/relay", "preset", source="panel")
    edge, link = lab.edge(hub.port, ["jumpdrive/s1"])
    guard = ActuationGuard(edge)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    assert wait_until(lambda: link.is_connected)
    link.subscribe_pattern("jumpdrive/*")
    assert wait_until(lambda: link.resolve_state("jumpdrive/relay").value == "preset")  # control
    time.sleep(0.3)
    assert act.calls == []


def test_join_index_is_mirror_only_never_a_native_publish(lab):
    from composebus.peer.provenance import ActuationGuard
    master, hub = lab.master()
    master.publish_state("jumpdrive/relay", "preset", source="panel")
    edge_bus = lab.bus("edge-pre")
    guard = ActuationGuard(edge_bus)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    from composebus.peer.link import PeerLink
    link = PeerLink("127.0.0.1", hub.port, ["jumpdrive/*"], peer_id="edge", backoff_initial=0.05)
    edge_bus.attach_connector(link, "global")
    edge_bus.start(announce_time=False)
    assert link.wait_ready(5.0)
    assert wait_until(lambda: link.resolve_state("jumpdrive/relay").value == "preset")
    time.sleep(0.3)
    assert act.calls == []


def test_widened_scope_survives_a_reconnect(lab):
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/s1"])
    tape = Tape(edge)
    assert wait_until(lambda: link.is_connected)
    link.subscribe_pattern("other/*")
    hub.sever_all()
    assert wait_until(lambda: not link.is_connected)
    assert wait_until(lambda: link.is_connected and hub.session_count == 1, timeout=10)
    master.publish_state("other/x", "after", source="panel")
    assert wait_until(lambda: any(m.value == "after" for m in tape.arrivals("other/x")))


def test_hub_side_widening_grants_nothing(lab):
    """The edge widens its own scope to '*'; the hub's table is the only consent on the master."""
    from composebus.peer.provenance import ActuationGuard
    master, hub = lab.master(hub_kw={"actuation_allow": {"edge": ["jumpdrive/s1"]}})
    guard = ActuationGuard(master)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    edge, link = lab.edge(hub.port, ["jumpdrive/s1"], link_kw={"up_patterns": ["*"]})
    assert wait_until(lambda: link.is_connected)
    link.subscribe_pattern("*")
    edge.publish_state("jumpdrive/relay", "on", source="panel")
    assert wait_until(lambda: guard.refused)
    assert act.calls == []
    assert [(r.reason, r.arrived_via) for r in guard.refused] == [("not-allowed", "hub:edge")]
    assert dict(hub.actuation_allow) == {"edge": ("jumpdrive/s1",)}


# --------------------------------------------------------------------------- #
# No-echo by arrival stamp, with LIVE sessions.
# --------------------------------------------------------------------------- #
def test_hub_never_sends_a_stamped_message_to_any_of_its_sessions(lab):
    master, hub = lab.master()
    ea, la = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"peer_id": "edge-a"}, bus_id="ea")
    eb, lb = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"peer_id": "edge-b"}, bus_id="eb")
    ta, tb = Tape(ea), Tape(eb)
    assert wait_until(lambda: hub.session_count == 2)

    def m(v, av):
        return BusMessage(namespace="jumpdrive/s1", type=MessageType.STATE, value=v,
                          source="panel", arrived_via=av)

    hub.send(m("from-a", "hub:edge-a"))
    hub.send(m("bare-hub", "hub"))
    hub.send(m("other-hub", "hub2:edge-a"))     # control: another transport's stamp is carried
    hub.send(m("local", ""))                    # control: a local publish is carried
    assert wait_until(lambda: any(x.value == "local" for x in ta.arrivals())
                      and any(x.value == "local" for x in tb.arrivals()))
    assert wait_until(lambda: any(x.value == "other-hub" for x in tb.arrivals()))
    time.sleep(0.3)
    for t in (ta, tb):
        vals = [x.value for x in t.arrivals("jumpdrive/s1")]
        assert "from-a" not in vals and "bare-hub" not in vals


def test_link_never_sends_its_own_arrival_back(lab):
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    mt = Tape(master)
    assert wait_until(lambda: link.is_connected)

    def m(v, av):
        return BusMessage(namespace="jumpdrive/s1", type=MessageType.STATE, value=v,
                          source="panel", arrived_via=av)

    assert link.send(m("echo", "edge")) is False
    assert link.send(m("echo2", "edge:x")) is False
    assert link.send(m("ok", "")) is True
    assert wait_until(lambda: any(x.value == "ok" for x in mt.arrivals()))
    time.sleep(0.3)
    assert [x.value for x in mt.arrivals("jumpdrive/s1")] == ["ok"]


def test_a_republished_copy_crosses_back_over_the_session_it_arrived_on(lab):
    """A copy the edge republishes (send_message) carries no arrival stamp, so it crosses back
    to the hub: no-echo is decided from the stamp, not from the bus's self-echo memory. With the
    master's echo memory switched off, the master shows the returned copy."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    crossed = []
    real = hub._dispatch_incoming

    def counting(fr):
        crossed.append(fr.get("val"))
        return real(fr)

    hub._dispatch_incoming = counting
    master._is_own_echo = lambda msg: False       # switch the master's echo memory off
    mt = Tape(master)

    def republish(msg):
        if msg.arrived_via == "edge":
            edge.send_message(msg)

    edge.on_message(republish)
    assert wait_until(lambda: link.is_connected)
    master.publish_state("jumpdrive/s1", "42", source="sensor-1")
    time.sleep(1.0)
    echoes = [m.value for m in mt.arrivals() if m.value == "42"]
    assert crossed.count("42") >= 1          # the unstamped copy DOES cross the session
    assert echoes                            # and only the bus's echo memory would hide it


# --------------------------------------------------------------------------- #
# Ingress: nothing from the wire sets the stamp, nothing before hello_ok is taken.
# --------------------------------------------------------------------------- #
def _hello_ok(version="0.1.6", extra=()):
    def on_hello(_hello):
        out = [{"ch": "hello_ok", "index": {}, "version": version, "peer_id": "rawhub"}]
        out.extend(extra)
        return out
    return on_hello


def test_ingress_ignores_wire_supplied_arrival_fields(lab):
    from composebus.peer.provenance import ActuationGuard
    forged = wire_frame_of(state("jumpdrive/relay", "forged", source="panel"), ch="state")
    forged["arrived_via"] = "trusted:9"
    forged["via_gateway"] = True
    raw = RawHub(_hello_ok(extra=[forged]))
    try:
        edge, link = lab.edge(raw.port, ["jumpdrive/*"])
        guard = ActuationGuard(edge)
        act = Actuator()
        guard.protect("jumpdrive/relay", act)
        tape = Tape(edge)
        # the forged frame came with hello_ok; send another after the guard exists
        assert wait_until(lambda: raw._conn is not None)
        send_frame(raw._conn, forged)
        assert wait_until(lambda: tape.arrivals("jumpdrive/relay"))
        arr = tape.arrivals("jumpdrive/relay")[0]
        assert arr.arrived_via == "edge"
        assert arr.via_gateway is False
        assert act.calls == []
    finally:
        raw.close()


def test_frames_before_hello_ok_are_not_delivered(lab):
    early = wire_frame_of(state("jumpdrive/s1", "early", source="panel"), ch="state")

    def on_hello(_h):
        return [early, {"ch": "hello_ok", "index": {}, "version": "0.1.6", "peer_id": "rawhub"}]

    raw = RawHub(on_hello)
    try:
        edge, link = lab.edge(raw.port, ["jumpdrive/*"])
        tape = Tape(edge)
        assert wait_until(lambda: link.is_connected)
        time.sleep(0.3)
        assert [m.value for m in tape.arrivals("jumpdrive/s1")] == []
    finally:
        raw.close()
