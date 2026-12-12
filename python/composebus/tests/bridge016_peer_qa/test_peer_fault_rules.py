"""The fault rules of the peer transport where one link becomes several, and two hardening rules.

* A hub with several edges (REQ-PEER-CRITICAL-DURING-OUTAGE, REQ-PEER-COMMAND-FAILS-FAST): a
  critical write or a command "sent while the link is down" means that no live session whose
  scope covers the name can carry it. Only then does the hub fail fast (send returns False, one
  link-down fault, refused_while_down rises). When a live session in scope carries it, the down
  or forgotten edges get no fault and no hold; each is counted in dropped_while_down.
* An origin resolves a pending write on a link-down fault only when the fault came in through
  this bus's own transport, names that transport, and that transport is attached here. A fault
  that crossed a link from another bus never resolves a local write.
* A transport table that raises is a refusal with a record and a fault event (reason
  allows-error), like any other refusal.
* The peer reader refuses a frame longer than the declared max_payload_bytes before reading its
  body, counts it in oversize_refused and closes the session, before the handshake too.
"""

from __future__ import annotations

import json
import socket
import struct
import time

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType
from peer_support import (Actuator, RawEdge, RawHub, TableStub, Tape, deliver_over,
                          send_frame, state, wait_until)

LIMIT = 65536  # LINK-PEER-JSON max_payload_bytes


def _faults(bus):
    got = []
    bus.subscribe_events("_bus/fault", lambda n, t, d: got.append(dict(d)))
    return got


def _link_down(faults):
    return [f for f in faults if f.get("reason") == "link-down"]


def _two_edges_one_down(lab):
    """A master hub with edge-a live and edge-b known and down, both scoped jumpdrive/*."""
    master, hub = lab.master()
    ea, _ = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"peer_id": "edge-a"}, bus_id="ea")
    _, lb = lab.edge(hub.port, ["jumpdrive/*"],
                     link_kw={"peer_id": "edge-b", "backoff_initial": 30, "jitter": 0.0},
                     bus_id="eb")
    assert wait_until(lambda: hub.session_count == 2)
    lb.stop()
    assert wait_until(lambda: hub.session_count == 1)
    return master, hub, ea


# --------------------------------------------------------------------------- #
# A hub with several edges.
# --------------------------------------------------------------------------- #
def test_a_critical_write_acked_on_a_live_edge_is_not_faulted_for_a_down_edge(lab):
    from composebus.peer.critical import CriticalAckOrigin, CriticalAcker
    master, hub, ea = _two_edges_one_down(lab)
    got = []
    acker = CriticalAcker(ea, "jumpdrive/arm", "arm-acker",
                          handler=lambda ns, v: (got.append(v), "ok")[1])
    origin = CriticalAckOrigin(master)
    faults = _faults(master)
    try:
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["arm-acker"], source="o")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=3)
        time.sleep(0.3)
        assert origin.resolution(cid) == "acked"
        assert got == ["on"]                       # actuated exactly once
        assert _link_down(faults) == []
        assert hub.dropped_while_down == 1         # edge-b, counted not held
        assert hub.refused_while_down == 0
    finally:
        origin.close()
        acker.close()


def test_a_command_carried_to_a_live_edge_is_not_faulted_for_a_down_edge(lab):
    master, hub, ea = _two_edges_one_down(lab)
    master.declare_command("jumpdrive/print")
    tape = Tape(ea)
    faults = _faults(master)
    master.publish_state("jumpdrive/print", "go", source="panel")
    assert wait_until(lambda: [m.value for m in tape.arrivals("jumpdrive/print")] == ["go"])
    assert _link_down(faults) == []
    assert hub.dropped_while_down == 1
    assert hub.refused_while_down == 0


def _hub_with_no_live_session_in_scope(lab, case):
    """A master hub for which no live session covers jumpdrive/arm, in four ways."""
    if case == "never-connected":
        return lab.master()
    if case == "out-of-scope":
        master, hub = lab.master()
        lab.edge(hub.port, ["other/*"])
        assert wait_until(lambda: hub.session_count == 1)
        return master, hub
    hub_kw = {"event_max_age_s": 0.3} if case == "forgotten" else {}
    master, hub = lab.master(hub_kw=hub_kw)
    _, link = lab.edge(hub.port, ["jumpdrive/*"],
                       link_kw={"backoff_initial": 30, "jitter": 0.0})
    assert wait_until(lambda: hub.session_count == 1)
    link.stop()
    assert wait_until(lambda: hub.session_count == 0)
    if case == "forgotten":
        time.sleep(0.6)                            # past the hold limit
    return master, hub


@pytest.mark.parametrize("case", ["never-connected", "out-of-scope", "down", "forgotten"])
def test_a_hub_with_no_live_session_in_scope_fails_a_critical_write_fast(lab, case):
    from composebus.peer.critical import CriticalAckOrigin
    master, hub = _hub_with_no_live_session_in_scope(lab, case)
    returns = []
    real_send = hub.send
    hub.send = lambda msg: returns.append(real_send(msg)) or returns[-1]
    origin = CriticalAckOrigin(master)
    faults = _faults(master)
    try:
        t0 = time.monotonic()
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["nobody"], source="o")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=0.3)
        assert time.monotonic() - t0 < 0.3
        assert origin.resolution(cid) == "link-down"
        assert returns == [False]
        down = _link_down(faults)
        assert len(down) == 1 and down[0]["cid"] == cid
        assert down[0]["namespace"] == "jumpdrive/arm" and down[0]["transport"] == "hub"
        assert hub.refused_while_down == 1
        assert hub.dropped_while_down == 0
    finally:
        origin.close()


def test_a_hub_with_no_live_session_in_scope_fails_a_command_fast(lab):
    master, hub = lab.master()
    master.declare_command("jumpdrive/print")
    faults = _faults(master)
    master.publish_state("jumpdrive/print", "go", source="panel")
    down = _link_down(faults)
    assert [(d["namespace"], d["source"], d["transport"]) for d in down] == [
        ("jumpdrive/print", "panel", "hub")]
    assert "cid" not in down[0]
    assert hub.refused_while_down == 1


def test_an_event_or_a_state_never_fails_fast_at_a_hub(lab):
    """Negative control: only a command or a critical write fails fast."""
    master, hub = lab.master()
    faults = _faults(master)
    master.publish_state("jumpdrive/s1", "x", source="panel")
    master.publish_event("jumpdrive/alert", "e", data={}, source="panel")
    assert _link_down(faults) == []
    assert hub.refused_while_down == 0


# --------------------------------------------------------------------------- #
# A far fault never resolves a local write.
# --------------------------------------------------------------------------- #
def test_a_far_link_down_fault_does_not_resolve_a_local_write(lab):
    from composebus.peer.critical import CriticalAckOrigin
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*", "_bus/*"])
    tape = Tape(edge)
    origin = CriticalAckOrigin(edge)
    try:
        assert wait_until(lambda: link.is_connected)
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["nobody"], source="fx")
        master.publish_event("_bus/fault", "fault", data={
            "reason": "link-down", "namespace": "jumpdrive/arm", "source": "fx",
            "transport": "hub", "peer_id": "edge-b", "cid": cid}, source="hub")
        assert wait_until(lambda: tape.arrivals("_bus/fault"))   # it did cross (control)
        time.sleep(0.3)
        assert origin.resolution(cid) is None
        assert cid in origin.pending_cids()
    finally:
        origin.close()


def _fault(cid, transport):
    return BusMessage(namespace="_bus/fault", type=MessageType.EVENT, event_type="fault",
                      source=transport, data={"reason": "link-down", "namespace": "a/arm",
                                              "source": "o", "transport": transport,
                                              "cid": cid})


def _origin_on_a_stub_bus():
    from composebus.peer.critical import CriticalAckOrigin
    bus = ComposeIOBus(bus_id="b")
    can = TableStub("can")
    bus.attach_connector(can, "global")
    bus.start(announce_time=False)
    return bus, can, CriticalAckOrigin(bus, auto_retry=False)


def test_a_link_down_fault_resolves_only_through_its_own_attached_transport():
    bus, can, origin = _origin_on_a_stub_bus()
    try:
        cids = [origin.publish_critical("a/arm", "on", ack_from=["nobody"], source="o")
                for _ in range(4)]
        bus.publish_event("_bus/fault", "fault", data=_fault(cids[0], "can").data, source="o")
        deliver_over(can, _fault(cids[1], "other"))          # names another transport
        callback = [cb for cb in list(bus._on_message_callbacks)
                    if getattr(cb, "__self__", None) is origin][0]
        ghost = _fault(cids[2], "ghost")
        ghost.arrived_via = "ghost"                          # a transport not attached here
        callback(ghost)
        assert [origin.resolution(c) for c in cids[:3]] == [None, None, None]
        deliver_over(can, _fault(cids[3], "can"))            # positive control
        assert origin.resolution(cids[3]) == "link-down"
    finally:
        origin.close()
        bus.stop()


# --------------------------------------------------------------------------- #
# A raising actuation table is a recorded refusal.
# --------------------------------------------------------------------------- #
def test_a_raising_allows_is_refused_with_a_record_and_a_fault_event():
    from composebus.peer.provenance import ActuationGuard

    class Broken(TableStub):
        def allows(self, name, peer_id=None):
            raise RuntimeError("table broken")

    bus = ComposeIOBus(bus_id="b")
    broken = Broken("boom")
    bus.attach_connector(broken, "global")
    bus.start(announce_time=False)
    faults = _faults(bus)
    try:
        guard = ActuationGuard(bus)
        act = Actuator()
        guard.protect("jumpdrive/relay", act)
        deliver_over(broken, state("jumpdrive/relay", "on"))
        deliver_over(broken, state("jumpdrive/relay", "on2"))
        assert act.calls == []
        assert [(r.reason, r.arrived_via) for r in guard.refused] == [
            ("allows-error", "boom"), ("allows-error", "boom")]
        assert guard.refused_counts == {"allows-error": 2}
        assert [(f["reason"], f["refusal"]) for f in faults] == [
            ("actuation-refused", "allows-error")]
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# The receive-size limit.
# --------------------------------------------------------------------------- #
def _closed_by_far_side(sock, seconds=2.0):
    sock.settimeout(seconds)
    try:
        while True:
            if not sock.recv(65536):
                return True
    except socket.timeout:
        return False
    except OSError:
        return True


def _header_only(port, length, hello=None):
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    if hello is not None:
        send_frame(sock, hello)
    sock.sendall(struct.pack(">I", length))
    return sock


HELLO = {"ch": "hello", "token": "", "subs": ["jumpdrive/*"], "peer_id": "e1",
         "version": "0.1.6"}


@pytest.mark.parametrize("hello", [None, HELLO], ids=["before-hello", "after-hello"])
def test_the_hub_refuses_an_oversize_frame_before_reading_it(lab, hello):
    master, hub = lab.master()
    sock = _header_only(hub.port, LIMIT + 1, hello)
    try:
        assert _closed_by_far_side(sock)
        assert wait_until(lambda: hub.oversize_refused == 1)
        assert hub.session_count == 0
    finally:
        sock.close()


def _frame_of_length(n):
    """A state frame for jumpdrive/s1 whose JSON body is exactly n bytes."""
    frame = {"ch": "write"}
    frame.update(state("jumpdrive/s1", "", source="panel").to_json())
    base = len(json.dumps(frame, separators=(",", ":")).encode("utf-8"))
    frame["val"] = "x" * (n - base)
    assert len(json.dumps(frame, separators=(",", ":")).encode("utf-8")) == n
    return frame


def test_a_frame_at_the_limit_is_taken_and_one_byte_over_is_not(lab):
    master, hub = lab.master()
    tape = Tape(master)
    raw = RawEdge(hub.port, HELLO)
    try:
        assert raw.read_for(0.4)[0]["ch"] == "hello_ok"
        send_frame(raw.sock, _frame_of_length(LIMIT))
        assert wait_until(lambda: tape.arrivals("jumpdrive/s1"))
        assert hub.oversize_refused == 0 and hub.session_count == 1
        send_frame(raw.sock, _frame_of_length(LIMIT + 1))
        assert wait_until(lambda: hub.oversize_refused == 1)
        assert wait_until(lambda: hub.session_count == 0)
        assert len(tape.arrivals("jumpdrive/s1")) == 1
    finally:
        raw.close()


def test_the_link_refuses_an_oversize_frame_from_its_hub(lab):
    def on_hello(_h):
        return [{"ch": "hello_ok", "index": {}, "version": "0.1.6", "peer_id": "rawhub"}]

    raw = RawHub(on_hello)
    try:
        edge, link = lab.edge(raw.port, ["jumpdrive/*"],
                              link_kw={"backoff_initial": 30, "jitter": 0.0})
        assert wait_until(lambda: link.is_connected)
        assert wait_until(lambda: raw._conn is not None)
        raw._conn.sendall(struct.pack(">I", LIMIT + 1))
        assert wait_until(lambda: link.oversize_refused == 1)
        assert wait_until(lambda: not link.is_connected)
    finally:
        raw.close()
