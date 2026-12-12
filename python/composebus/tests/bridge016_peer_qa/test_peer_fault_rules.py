"""The fault rules of the peer transport where one link becomes several, and two hardening rules.

* A hub with several edges (REQ-PEER-CRITICAL-DURING-OUTAGE, REQ-PEER-COMMAND-FAILS-FAST): the
  hub acts only on names it routes. It fails a critical write or a command fast (send returns
  False, one link-down fault, refused_while_down rises) only when at least one KNOWN edge's
  scope covers the name and none of those edges carried it. When a live session in scope
  carries it, the down edges in scope get no fault and no hold; each is counted in
  dropped_while_down. When no known edge's scope covers the name (no edge known, out of scope,
  or forgotten), the hub is not a route for it: it does nothing and send returns True.
* A peer transport marks the link-down fault it delivers about itself structurally: the bus
  stamps it `<transport_id>:` with an EMPTY detail, a form no wire arrival has. An origin
  resolves a pending write only on a fault of exactly that form, whose transport id is the one
  the fault names, attached to its bus. A fault that crossed a link never resolves a local
  write, whatever its data says.
* A transport table that raises is a refusal with a record and a fault event (reason
  allows-error), like any other refusal.
* Receive limits by frame kind. Before the handshake only a hello is taken, up to
  max_payload_bytes. After it, a data frame (state, evt, write, crit, ack) is limited to
  max_payload_bytes, and a control frame carrying the join index or a fetch result (hello_ok,
  subs_ok, fetch_res) to max_control_frame_bytes (16 MiB unless configured). A frame over the
  limit is counted in oversize_refused and closes the session. A sender refuses a data frame
  over max_payload_bytes (send returns False, counted in oversize_refused): it is never sent to
  be cut off at the far end.
"""

from __future__ import annotations

import json
import socket
import struct
import time

import pytest
from composebus.bus import ComposeIOBus
from composebus.peer import frame as F
from composebus.transport import BusMessage, MessageType
from peer_support import (
    Actuator,
    RawEdge,
    RawHub,
    TableStub,
    Tape,
    deliver_over,
    event,
    send_frame,
    state,
    wait_until,
)

LIMIT = 65536  # LINK-PEER-JSON max_payload_bytes
CONTROL_LIMIT = 16 * 1024 * 1024  # the default max_control_frame_bytes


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
    from composebus.peer.critical import CriticalAcker, CriticalAckOrigin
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


def _recording_send(hub):
    """Wrap hub.send to record (namespace, type, returned) for every call."""
    calls = []
    real_send = hub.send

    def send(msg):
        out = real_send(msg)
        calls.append((msg.namespace, msg.type, out))
        return out

    hub.send = send
    return calls


def _returns_for(calls, namespace):
    return [out for ns, kind, out in calls if ns == namespace and kind == MessageType.STATE]


def test_a_master_with_a_local_acker_and_no_edge_is_acked_with_no_fault(lab):
    """The hub is not a route for a name no known edge covers: a critical write whose origin
    and acker are both on the master is acked, with no link-down fault."""
    from composebus.peer.critical import CriticalAcker, CriticalAckOrigin
    master, hub = lab.master()
    calls = _recording_send(hub)
    got = []
    acker = CriticalAcker(master, "jumpdrive/arm", "arm-acker",
                          handler=lambda ns, v: (got.append(v), "ok")[1])
    origin = CriticalAckOrigin(master)
    faults = _faults(master)
    try:
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["arm-acker"], source="o")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=3)
        time.sleep(0.2)
        assert origin.resolution(cid) == "acked"
        assert got == ["on"]
        assert _link_down(faults) == []
        assert _returns_for(calls, "jumpdrive/arm") == [True]
        assert hub.refused_while_down == 0
    finally:
        origin.close()
        acker.close()


def test_a_global_command_on_a_hub_with_no_edge_raises_no_fault(lab):
    master, hub = lab.master()
    calls = _recording_send(hub)
    master.declare_command("jumpdrive/print")
    faults = _faults(master)
    master.publish_state("jumpdrive/print", "go", source="panel")
    assert _link_down(faults) == []
    assert _returns_for(calls, "jumpdrive/print") == [True]
    assert hub.refused_while_down == 0


def _known_edges_in_scope_all_down(lab, case):
    """A master hub whose known edges covering jumpdrive/* are all down: one, or two."""
    master, hub = lab.master()
    links = []
    for peer_id in (["edge-a"] if case == "one-down" else ["edge-a", "edge-b"]):
        _, link = lab.edge(hub.port, ["jumpdrive/*"], bus_id=peer_id,
                           link_kw={"peer_id": peer_id, "backoff_initial": 30, "jitter": 0.0})
        links.append(link)
    assert wait_until(lambda: hub.session_count == len(links))
    for link in links:
        link.stop()
    assert wait_until(lambda: hub.session_count == 0)
    return master, hub, len(links)


@pytest.mark.parametrize("case", ["one-down", "two-down"])
def test_a_known_edge_in_scope_that_is_down_fails_a_critical_write_fast(lab, case):
    from composebus.peer.critical import CriticalAckOrigin
    master, hub, n = _known_edges_in_scope_all_down(lab, case)
    calls = _recording_send(hub)
    origin = CriticalAckOrigin(master)
    faults = _faults(master)
    try:
        t0 = time.monotonic()
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["nobody"], source="o")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=0.3)
        assert time.monotonic() - t0 < 0.3
        assert origin.resolution(cid) == "link-down"
        assert _returns_for(calls, "jumpdrive/arm") == [False]
        down = _link_down(faults)
        assert len(down) == 1 and down[0]["cid"] == cid
        assert down[0]["namespace"] == "jumpdrive/arm" and down[0]["transport"] == "hub"
        assert down[0].get("peer_id") == ("edge-a" if n == 1 else None)
        assert hub.refused_while_down == 1
        assert hub.dropped_while_down == 0
    finally:
        origin.close()


def test_a_known_edge_in_scope_that_is_down_fails_a_command_fast(lab):
    master, hub, _ = _known_edges_in_scope_all_down(lab, "one-down")
    calls = _recording_send(hub)
    master.declare_command("jumpdrive/print")
    faults = _faults(master)
    master.publish_state("jumpdrive/print", "go", source="panel")
    down = _link_down(faults)
    assert [(d["namespace"], d["source"], d["transport"], d["peer_id"]) for d in down] == [
        ("jumpdrive/print", "panel", "hub", "edge-a")]
    assert "cid" not in down[0]
    assert _returns_for(calls, "jumpdrive/print") == [False]
    assert hub.refused_while_down == 1


def _hub_that_routes_no_edge_for_the_name(lab, case):
    """A master hub on which no KNOWN edge's scope covers jumpdrive/arm, in three ways."""
    if case == "no-edge-known":
        return lab.master()
    if case == "out-of-scope":
        master, hub = lab.master()
        lab.edge(hub.port, ["other/*"])
        assert wait_until(lambda: hub.session_count == 1)
        return master, hub
    master, hub = lab.master(hub_kw={"event_max_age_s": 0.3})
    _, link = lab.edge(hub.port, ["jumpdrive/*"],
                       link_kw={"backoff_initial": 30, "jitter": 0.0})
    assert wait_until(lambda: hub.session_count == 1)
    link.stop()
    assert wait_until(lambda: hub.session_count == 0)
    time.sleep(0.6)                                # past the hold limit: forgotten
    return master, hub


@pytest.mark.parametrize("case", ["no-edge-known", "out-of-scope", "forgotten"])
def test_a_hub_that_routes_no_edge_for_the_name_does_nothing(lab, case):
    """Not a route: send returns True, no fault, nothing counted; the origin resolves the
    write by its own acker or its own timeout."""
    from composebus.peer.critical import CriticalAckOrigin
    master, hub = _hub_that_routes_no_edge_for_the_name(lab, case)
    calls = _recording_send(hub)
    origin = CriticalAckOrigin(master)
    faults = _faults(master)
    try:
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["nobody"], source="o")
        time.sleep(0.3)
        assert origin.resolution(cid) is None
        assert cid in origin.pending_cids()
        returns = _returns_for(calls, "jumpdrive/arm")   # the origin's retries ride too
        assert returns and set(returns) == {True}
        assert _link_down(faults) == []
        assert hub.refused_while_down == 0
        assert hub.dropped_while_down == 0
    finally:
        origin.close()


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


def test_a_far_fault_naming_the_receiving_link_does_not_resolve(lab):
    """The probe: a fault published on the master that names the EDGE's own transport id and
    carries the edge origin's cid crosses the link with the link's plain stamp (`edge`), never
    the own-fault form (`edge:`), so it resolves nothing."""
    from composebus.peer.critical import CriticalAckOrigin
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*", "_bus/*"])
    stamps = []
    edge.on_message(lambda m: stamps.append(m.arrived_via) if m.namespace == "_bus/fault"
                    else None)
    origin = CriticalAckOrigin(edge)
    try:
        assert wait_until(lambda: link.is_connected)
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["nobody"], source="fx")
        master.publish_event("_bus/fault", "fault", data={
            "reason": "link-down", "namespace": "jumpdrive/arm", "source": "fx",
            "transport": "edge", "cid": cid}, source="edge")
        assert wait_until(lambda: stamps)                    # it did cross (control)
        assert stamps == ["edge"]
        time.sleep(0.3)
        assert origin.resolution(cid) is None
        assert cid in origin.pending_cids()
    finally:
        origin.close()


def test_each_peer_transport_marks_its_own_link_down_fault(lab):
    """The structural mark: the bus stamps a peer transport's own link-down fault
    `<transport_id>:` with an empty detail, on the link and on the hub."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 30, "jitter": 0.0})
    seen = {"edge": [], "master": []}
    for name, bus in (("edge", edge), ("master", master)):
        bus.on_message(lambda m, name=name: seen[name].append(m.arrived_via)
                       if m.namespace == "_bus/fault" else None)
    assert wait_until(lambda: hub.session_count == 1)
    link.stop()
    assert wait_until(lambda: hub.session_count == 0)
    edge.declare_command("jumpdrive/print")
    master.declare_command("jumpdrive/print")
    edge.publish_state("jumpdrive/print", "go", source="panel")
    master.publish_state("jumpdrive/print", "go", source="panel")
    assert seen == {"edge": ["edge:"], "master": ["hub:"]}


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


def test_a_link_down_fault_resolves_only_in_the_own_fault_form_of_an_attached_transport():
    bus, can, origin = _origin_on_a_stub_bus()
    try:
        cids = [origin.publish_critical("a/arm", "on", ack_from=["nobody"], source="o")
                for _ in range(7)]
        bus.publish_event("_bus/fault", "fault", data=_fault(cids[0], "can").data, source="o")
        deliver_over(can, _fault(cids[1], "can"))                       # a wire arrival: `can`
        deliver_over(can, _fault(cids[2], "can"), arrived_via=":peer")  # a session: `can:peer`
        deliver_over(can, _fault(cids[3], "other"), arrived_via=":")    # names another transport
        callback = [cb for cb in list(bus._on_message_callbacks)
                    if getattr(cb, "__self__", None) is origin][0]
        ghost = _fault(cids[4], "ghost")
        ghost.arrived_via = "ghost:"                                    # not attached here
        callback(ghost)
        plain = _fault(cids[5], "can")
        plain.arrived_via = "can"                                       # the plain stamp, handed in
        callback(plain)
        assert [origin.resolution(c) for c in cids[:6]] == [None] * 6
        deliver_over(can, _fault(cids[6], "can"), arrived_via=":")      # positive control: `can:`
        assert origin.resolution(cids[6]) == "link-down"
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
# Receive limits by frame kind, and the sender's check.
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


def _size(frame):
    """A frame's length on the wire: its compact JSON body."""
    return len(json.dumps(frame, separators=(",", ":")).encode("utf-8"))


def _padded(frame, key, n):
    """`frame` with `key` padded so that the body is exactly n bytes."""
    frame = dict(frame, **{key: ""})
    frame[key] = "x" * (n - _size(frame))
    assert _size(frame) == n
    return frame


def _state_of_frame_size(n, namespace="jumpdrive/s1"):
    """A STATE whose peer frame body is exactly n bytes (a `write` and a `state` frame have
    the same length). One message is padded in place: its timestamp's length is kept."""
    msg = state(namespace, "", source="panel")
    msg.value = "x" * (n - _size(F.msg_to_frame(msg)))
    assert _size(F.msg_to_frame(msg)) == n
    return msg


@pytest.mark.parametrize("hello", [None, HELLO], ids=["before-hello", "after-hello"])
def test_the_hub_refuses_an_oversize_frame_before_reading_it(lab, hello):
    _master, hub = lab.master()
    sock = _header_only(hub.port, LIMIT + 1, hello)
    try:
        assert _closed_by_far_side(sock)
        assert wait_until(lambda: hub.oversize_refused == 1)
        assert hub.session_count == 0
    finally:
        sock.close()


def test_a_whole_pre_handshake_frame_one_byte_over_closes_the_session(lab):
    """Before the handshake only a hello is taken, up to max_payload_bytes, not the larger
    control limit: a 65537-byte hello, sent whole, closes the session unanswered."""
    _master, hub = lab.master()
    sock = socket.create_connection(("127.0.0.1", hub.port), timeout=2.0)
    try:
        send_frame(sock, _padded(HELLO, "token", LIMIT + 1))
        assert _closed_by_far_side(sock)
        assert wait_until(lambda: hub.oversize_refused == 1)
        assert hub.session_count == 0
    finally:
        sock.close()


def test_a_frame_at_the_limit_is_taken_and_one_byte_over_is_not(lab):
    master, hub = lab.master()
    tape = Tape(master)
    raw = RawEdge(hub.port, HELLO)
    try:
        assert raw.read_for(0.4)[0]["ch"] == "hello_ok"
        frame = {"ch": "write"}
        frame.update(state("jumpdrive/s1", "", source="panel").to_json())
        send_frame(raw.sock, _padded(frame, "val", LIMIT))
        assert wait_until(lambda: tape.arrivals("jumpdrive/s1"))
        assert hub.oversize_refused == 0 and hub.session_count == 1
        send_frame(raw.sock, _padded(frame, "val", LIMIT + 1))
        assert wait_until(lambda: hub.oversize_refused == 1)
        assert wait_until(lambda: hub.session_count == 0)
        assert len(tape.arrivals("jumpdrive/s1")) == 1
    finally:
        raw.close()


def _raw_hub_session(lab, **link_kw):
    def on_hello(_h):
        return [{"ch": "hello_ok", "index": {}, "version": "0.1.6", "peer_id": "rawhub"}]

    raw = RawHub(on_hello)
    edge, link = lab.edge(raw.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 30, "jitter": 0.0, **link_kw})
    assert wait_until(lambda: link.is_connected)
    assert wait_until(lambda: raw._conn is not None)
    return raw, edge, link


def test_the_link_refuses_a_data_frame_over_max_payload_bytes_from_its_hub(lab):
    """A data frame is limited to max_payload_bytes on the link too, though the link takes
    control frames up to the larger control limit: a whole 65537-byte state frame is refused,
    never delivered, and the session closes."""
    raw, edge, link = _raw_hub_session(lab)
    tape = Tape(edge)
    try:
        frame = {"ch": "state"}
        frame.update(state("jumpdrive/s1", "", source="panel").to_json())
        send_frame(raw._conn, _padded(frame, "val", LIMIT + 1))
        assert wait_until(lambda: link.oversize_refused == 1)
        assert wait_until(lambda: not link.is_connected)
        assert tape.arrivals("jumpdrive/s1") == []
    finally:
        raw.close()


def test_the_link_refuses_a_frame_over_max_control_frame_bytes_before_reading_it(lab):
    raw, _edge, link = _raw_hub_session(lab, max_control_frame_bytes=200_000)
    try:
        assert link.max_control_frame_bytes == 200_000
        raw._conn.sendall(struct.pack(">I", 200_001))
        assert wait_until(lambda: link.oversize_refused == 1)
        assert wait_until(lambda: not link.is_connected)
    finally:
        raw.close()


def test_max_control_frame_bytes_is_a_keyword_of_both_transports():
    from composebus.peer.hub import PeerHub
    from composebus.peer.link import PeerLink
    assert PeerHub().max_control_frame_bytes == CONTROL_LIMIT
    assert PeerLink("127.0.0.1", 1, ["a/*"]).max_control_frame_bytes == CONTROL_LIMIT
    assert PeerHub(max_control_frame_bytes=LIMIT * 2).max_control_frame_bytes == LIMIT * 2
    for bad in (0, -1, 1.5, True, "16M"):
        with pytest.raises(ValueError):
            PeerHub(max_control_frame_bytes=bad)


def test_a_one_mib_join_index_connects(lab):
    master, hub = lab.master()
    value = "v" * 4096
    for i in range(256):
        master.publish_state(f"jumpdrive/big{i}", value, source="panel")
    _edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    assert wait_until(lambda: link.is_connected, timeout=5)
    assert link.oversize_refused == 0
    assert link.resolve_state("jumpdrive/big0").value == value
    assert link.resolve_state("jumpdrive/big255").value == value
    time.sleep(0.2)
    assert link.is_connected and link.reconnect_count == 0


def test_a_fetch_result_over_max_payload_bytes_is_taken(lab):
    body = bytes(range(256)) * 3200                  # 819200 bytes; about 1.1 MB in base64
    _master, hub = lab.master(hub_kw={"resolver": lambda uri: body})
    _edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    assert wait_until(lambda: link.is_connected)
    got = link.fetch("bus://assets/big.bin", timeout=5.0)
    assert got.status == "fetched" and got.value == body
    assert link.oversize_refused == 0 and link.is_connected


def test_a_data_frame_one_byte_over_is_refused_at_the_link_sender(lab):
    master, hub = lab.master()
    tape = Tape(master)
    _edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    assert wait_until(lambda: link.is_connected)
    assert link.send(_state_of_frame_size(LIMIT + 1)) is False
    assert link.oversize_refused == 1
    assert link.send(_state_of_frame_size(LIMIT)) is True     # at the limit: sent (control)
    assert wait_until(lambda: tape.arrivals("jumpdrive/s1"))
    time.sleep(0.2)
    assert len(tape.arrivals("jumpdrive/s1")) == 1
    assert len(tape.arrivals("jumpdrive/s1")[0].value) < LIMIT
    assert hub.oversize_refused == 0 and hub.session_count == 1
    assert link.is_connected and link.oversize_refused == 1


def test_a_data_frame_one_byte_over_is_refused_at_the_hub_sender(lab):
    _master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    tape = Tape(edge)
    assert wait_until(lambda: hub.session_count == 1)
    assert hub.send(_state_of_frame_size(LIMIT + 1)) is False
    assert hub.oversize_refused == 1
    assert hub.send(_state_of_frame_size(LIMIT)) is True      # at the limit: sent (control)
    assert wait_until(lambda: tape.arrivals("jumpdrive/s1"))
    time.sleep(0.2)
    assert len(tape.arrivals("jumpdrive/s1")) == 1
    assert link.oversize_refused == 0 and link.is_connected
    assert hub.session_count == 1 and hub.oversize_refused == 1


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_a_held_event_its_replay_mark_takes_over_the_limit_is_refused_at_the_sender(lab):
    """The replay mark adds bytes: an event held at the limit is over it when replayed, and the
    link refuses it at the reconnect rather than send it to be cut off at the hub."""
    port = _free_port()
    _edge, link = lab.edge(port, ["jumpdrive/*"], wait=False,
                          link_kw={"up_patterns": ["jumpdrive/*"], "backoff_max": 0.2})
    msg = event("jumpdrive/alert", "fired", source="panel", data={"pad": ""})
    msg.data["pad"] = "x" * (LIMIT - _size(F.msg_to_frame(msg)))
    assert _size(F.msg_to_frame(msg)) == LIMIT
    assert link.send(msg) is True                              # held, at the limit
    assert link.oversize_refused == 0
    master, hub = lab.master(hub_kw={"port": port})
    tape = Tape(master)
    assert wait_until(lambda: link.is_connected, timeout=8)
    assert wait_until(lambda: link.oversize_refused == 1)
    time.sleep(0.2)
    assert tape.arrivals("jumpdrive/alert") == []
    assert hub.oversize_refused == 0 and link.is_connected and link.reconnect_count == 0
