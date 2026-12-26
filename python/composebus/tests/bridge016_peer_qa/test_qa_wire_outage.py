"""Regression tests from an independent review: the version handshake and 0.1.5 frames
(REQ-PEER-VERSION-IN-HANDSHAKE), and outage behaviour (REQ-PEER-EVENT-BUFFER-BOUND,
-EVENT-AGE-LIMIT, -CRITICAL-DURING-OUTAGE, -FRAME-CARRIES-TTL; a critical write refused while the
link is down resolves "link-down")."""

from __future__ import annotations

import socket
import threading
import time

import pytest

import composebus
from composebus.transport import BusMessage, MessageType
from peer_support import RawEdge, RawHub, Tape, send_frame, wait_until

OUR = composebus.__version__


# --------------------------------------------------------------------------- #
# The hub's version gate, from a hand-written edge.
# --------------------------------------------------------------------------- #
ABSENT = object()


@pytest.mark.parametrize("theirs,accepted", [
    ("0.1.6", True), ("0.1.7", True), ("0.1.10", True), ("0.2.0", True), ("1.0.0", True),
    (ABSENT, False), ("0.1.5", False), ("", False), (6, False), ("0.1", False),
    ("garbage", False), ("0.0.9", False), (None, False), ("0.1.5.99", False),
])
def test_hub_version_gate(lab, theirs, accepted):
    master, hub = lab.master()
    tape = Tape(master)
    hello = {"ch": "hello", "token": "", "subs": ["jumpdrive/*"], "peer_id": "e1"}
    if theirs is not ABSENT:
        hello["version"] = theirs
    raw = RawEdge(hub.port, hello)
    try:
        frames = raw.read_for(0.6)
        first = frames[0]
        if accepted:
            assert first["ch"] == "hello_ok" and first.get("version") == OUR
            assert wait_until(lambda: hub.session_count == 1)
            assert hub.version_refused == 0
        else:
            assert first["ch"] == "hello_reject"
            assert first["reason"] == "peer-version-mismatch"
            assert first.get("version") == OUR
            assert hub.version_refused == 1
            want = "unknown" if theirs in (ABSENT, None, "") else str(theirs)
            assert tuple(hub.last_version_refusal) == ("e1", want, "peer-version-mismatch", OUR)
            assert hub.session_count == 0
            assert [m for m in tape.arrivals()] == []
    finally:
        raw.close()


def test_exact_0_1_5_hello_then_0_1_5_frames_reach_nothing(lab):
    """The hello and frames exactly as composeio.peer at c83b930 wrote them."""
    master, hub = lab.master()
    tape = Tape(master)
    raw = RawEdge(hub.port, {"ch": "hello", "token": "", "subs": ["jumpdrive/*"],
                             "peer_id": "edge"})
    try:
        for fr in ({"ch": "write", "ns": "jumpdrive/s1", "val": "x", "src": "panel"},
                   {"ch": "crit", "ns": "jumpdrive/arm", "val": "on", "src": "panel", "cid": 1}):
            try:
                send_frame(raw.sock, fr)
            except OSError:
                pass
        frames = raw.read_for(0.6)
        assert frames and frames[0]["ch"] == "hello_reject"
        assert frames[0]["reason"] == "peer-version-mismatch"
        time.sleep(0.2)
        assert tape.arrivals() == []
        assert hub.version_refused == 1 and hub.malformed == 0 and hub.session_count == 0
    finally:
        raw.close()


def test_0_1_5_format_frame_on_an_authed_session_is_malformed_and_dropped(lab):
    master, hub = lab.master()
    tape = Tape(master)
    raw = RawEdge(hub.port, {"ch": "hello", "token": "", "subs": ["jumpdrive/*"],
                             "peer_id": "edge", "version": OUR})
    try:
        assert raw.read_for(0.4)[0]["ch"] == "hello_ok"
        send_frame(raw.sock, {"ch": "write", "ns": "jumpdrive/s1", "val": "x", "src": "panel"})
        assert wait_until(lambda: hub.malformed == 1)
        assert tape.arrivals() == []
        assert hub.session_count == 1                    # session survives
    finally:
        raw.close()


def test_link_refuses_a_0_1_5_hub_and_trusts_nothing_it_sent(lab):
    """A 0.1.5 hub's hello_ok (no version, no peer_id) carrying an index and followed by a
    state frame: the link refuses, loads no index into its mirror, delivers nothing."""
    late = {"ch": "state", "ns": "jumpdrive/s1", "val": "old-live", "src": "panel"}

    def on_hello(_h):
        return [{"ch": "hello_ok", "index": {"jumpdrive/s1": "old-index"}}, late]

    raw = RawHub(on_hello)
    try:
        edge, link = lab.edge(raw.port, ["jumpdrive/*"], wait=False,
                              link_kw={"backoff_initial": 5.0, "jitter": 0.0})
        tape = Tape(edge)
        assert wait_until(lambda: link.version_refused >= 1, timeout=4)
        time.sleep(0.3)
        assert link.is_connected is False
        assert tuple(link.last_version_refusal) == ("unknown", "unknown",
                                                    "peer-version-mismatch", OUR)
        assert link.resolve_state("jumpdrive/s1").value != "old-index"
        assert tape.arrivals() == []
        assert raw.received == []                       # nothing was sent to the old hub
    finally:
        raw.close()


# --------------------------------------------------------------------------- #
# Outage: critical write resolves "link-down", exactly and at once.
# --------------------------------------------------------------------------- #
def test_critical_write_at_link_down_resolves_link_down_at_once(lab):
    from composebus.peer.critical import CriticalAckOrigin, CriticalAcker
    master, hub = lab.master()
    got = []
    acker = CriticalAcker(master, "jumpdrive/arm", "arm-acker",
                          handler=lambda ns, v: (got.append(v), "ok")[1])
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 1.5, "jitter": 0.0})
    origin = CriticalAckOrigin(edge, backoff_ms=(50, 200, 1000))
    faults = []
    edge.subscribe_events("_bus/fault", lambda n, t, d: faults.append(dict(d)))
    try:
        assert wait_until(lambda: link.is_connected)
        hub.sever_all()
        assert wait_until(lambda: not link.is_connected)
        t0 = time.monotonic()
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["arm-acker"], source="panel")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=0.3)
        assert time.monotonic() - t0 < 0.3
        assert origin.resolution(cid) == "link-down"
        down = [d for d in faults if d.get("reason") == "link-down"]
        assert len(down) == 1 and down[0]["cid"] == cid and down[0]["namespace"] == "jumpdrive/arm"
        assert link.refused_while_down == 1
        assert wait_until(lambda: link.is_connected, timeout=10)
        time.sleep(1.5)                                  # past every retry offset
        assert got == []
        assert origin.silent_clear_count == 0
        assert len([d for d in faults if d.get("reason") == "link-down"]) == 1
    finally:
        origin.close()
        acker.close()


# --------------------------------------------------------------------------- #
# Outage at the HUB side: cap and age of the per-edge hold.
# --------------------------------------------------------------------------- #
def test_hub_event_cap_drops_oldest_for_a_down_edge(lab):
    master, hub = lab.master(hub_kw={"event_buffer_cap": 2})
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 1.5, "jitter": 0.0})
    got = []
    edge.subscribe_events("jumpdrive/alert", lambda n, t, d: got.append((t, dict(d))))
    assert wait_until(lambda: link.is_connected)
    hub.sever_all()
    assert wait_until(lambda: not link.is_connected and hub.session_count == 0)
    for i in range(1, 5):
        master.publish_event("jumpdrive/alert", f"e{i}", data={}, source="sensor")
    assert hub.events_dropped == 2
    assert wait_until(lambda: link.is_connected, timeout=10)
    assert wait_until(lambda: len(got) == 2)
    time.sleep(0.3)
    assert got == [("e3", {"replayed": True}), ("e4", {"replayed": True})]


def test_hub_event_age_limit_from_namespace(lab):
    master, hub = lab.master()
    master.ensure_namespace("jumpdrive/alert", event_max_age_s=1)
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 2.0, "jitter": 0.0})
    got = []
    edge.subscribe_events("jumpdrive/alert", lambda n, t, d: got.append(t))
    assert wait_until(lambda: link.is_connected)
    hub.sever_all()
    assert wait_until(lambda: not link.is_connected and hub.session_count == 0)
    master.publish_event("jumpdrive/alert", "old", data={}, source="sensor")
    assert wait_until(lambda: link.is_connected, timeout=10)
    time.sleep(0.4)
    assert got == []
    assert hub.events_age_refused == 1


def test_link_event_age_measured_from_hold(lab):
    """An event held well inside its limit is delivered (the positive control for the age rule)."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 0.5, "jitter": 0.0,
                                   "up_patterns": ["jumpdrive/*"], "event_max_age_s": 3})
    got = []
    master.subscribe_events("jumpdrive/alert", lambda n, t, d: got.append(t))
    assert wait_until(lambda: link.is_connected)
    hub.sever_all()
    assert wait_until(lambda: not link.is_connected)
    edge.publish_event("jumpdrive/alert", "young", data={}, source="panel")
    assert wait_until(lambda: link.is_connected, timeout=5)
    assert wait_until(lambda: "young" in got)
    assert link.events_age_refused == 0


# --------------------------------------------------------------------------- #
# ttl_ms reduced by the time queued, through a real MuxConn writer.
# --------------------------------------------------------------------------- #
class _SlowSock:
    def __init__(self, first_delay):
        self.sent = []
        self._delay = first_delay
        self._lock = threading.Lock()

    def sendall(self, data):
        with self._lock:
            d, self._delay = self._delay, 0
        if d:
            time.sleep(d)
        self.sent.append(data)

    def recv(self, n):
        time.sleep(5)
        return b""

    def close(self):
        pass


def test_ttl_reduced_by_queue_time_in_the_real_writer():
    import json
    from composebus.peer.frame import MuxConn, msg_to_frame
    sock = _SlowSock(0.4)
    conn = MuxConn(sock, lambda c, f: None, name="qa")
    conn.start()
    try:
        blocker = msg_to_frame(BusMessage(namespace="a/b", type=MessageType.STATE, value=1,
                                          source="s"))
        cmd = msg_to_frame(BusMessage(namespace="a/cmd", type=MessageType.STATE, value=1,
                                      source="s", ttl_ms=1000))
        conn.send(blocker)
        time.sleep(0.02)
        conn.send(cmd)
        assert wait_until(lambda: len(sock.sent) == 2, timeout=3)
        out = json.loads(sock.sent[1][4:].decode())
        assert out["ns"] == "a/cmd"
        assert 0 <= out["ttl_ms"] <= 700, out["ttl_ms"]
        assert cmd["ttl_ms"] == 1000                      # the queued frame was not written
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Several edges, and a fault from another bus.
# --------------------------------------------------------------------------- #
def test_hub_write_acked_by_a_live_edge_is_not_faulted_for_a_down_edge(lab):
    """Master origin, acker on edge-a (live), edge-b known and down, both in scope: the write
    is carried to edge-a, so no link-down fault is raised for edge-b and the origin resolves by
    the ack. edge-b is counted in dropped_while_down."""
    from composebus.peer.critical import CriticalAckOrigin, CriticalAcker
    master, hub = lab.master()
    ea, la = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"peer_id": "edge-a"}, bus_id="ea")
    eb, lb = lab.edge(hub.port, ["jumpdrive/*"],
                      link_kw={"peer_id": "edge-b", "backoff_initial": 30, "jitter": 0.0},
                      bus_id="eb")
    got = []
    acker = CriticalAcker(ea, "jumpdrive/arm", "arm-acker",
                          handler=lambda ns, v: (got.append(v), "ok")[1])
    origin = CriticalAckOrigin(master)
    try:
        assert wait_until(lambda: hub.session_count == 2)
        lb.stop()
        assert wait_until(lambda: hub.session_count == 1)
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["arm-acker"], source="o")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=3)
        time.sleep(0.5)
        assert origin.resolution(cid) == "acked"
        assert got == ["on"]
        assert hub.dropped_while_down == 1 and hub.refused_while_down == 0
    finally:
        origin.close()
        acker.close()


def test_far_link_down_fault_does_not_resolve_a_local_pending_write(lab):
    """A `_bus/fault` link-down event published on the master crosses to an edge whose scope
    covers `_bus/*`. It matches an edge origin's pending write by cid, namespace and source, but
    it came from another bus, so it resolves nothing."""
    from composebus.peer.critical import CriticalAckOrigin
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*", "_bus/*"])
    origin = CriticalAckOrigin(edge)
    try:
        assert wait_until(lambda: link.is_connected)
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["nobody"], source="fx")
        master.publish_event("_bus/fault", "fault", data={
            "reason": "link-down", "namespace": "jumpdrive/arm", "source": "fx",
            "transport": "hub", "peer_id": "edge-b", "cid": cid}, source="hub")
        assert not wait_until(lambda: origin.resolution(cid) is not None, timeout=1.0)
        assert cid in origin.pending_cids()
    finally:
        origin.close()
