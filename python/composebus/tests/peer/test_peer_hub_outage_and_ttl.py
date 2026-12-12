"""Two peer-transport rules the acceptance tests reach only from the edge side.

* The hub side of an outage (REQ-PEER-EVENT-REPLAY, REQ-PEER-COMMAND-FAILS-FAST,
  REQ-PEER-STATE-SNAPSHOT-ON-RECONNECT): while a known edge has no session, the
  hub holds the events in its scope and replays them, marked, when the edge comes
  back; a command for it is refused at once with a `link-down` fault on the master
  bus. A live event carries no mark (the negative control).
* ttl_ms and the send queue (REQ-PEER-FRAME-CARRIES-TTL): a frame's ttl_ms is
  reduced by the time it waited in the writer's queue; a frame that did not wait
  keeps it, and a frame with none gains none (the negative controls).
"""

from __future__ import annotations

import json
import struct
import threading
import time

from composebus.bus import ComposeIOBus
from composebus.peer import PeerHub, PeerLink
from composebus.peer.frame import MuxConn


def _wait(pred, timeout=8.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def test_the_hub_holds_events_for_a_down_edge_and_refuses_its_commands():
    master = ComposeIOBus(bus_id="master")
    hub = PeerHub(peer_id="hub")
    master.attach_connector(hub, "global")
    hub.bind_bus(master)
    master.start(announce_time=False)
    master.declare_command("jumpdrive/print")
    edge = ComposeIOBus(bus_id="edge")
    link = PeerLink("127.0.0.1", hub.port, ["jumpdrive/*"], peer_id="edge-x",
                    backoff_initial=1.0, jitter=0.0)
    edge.attach_connector(link, "global")
    edge.start(announce_time=False)
    try:
        assert link.wait_ready(5.0)
        events = []
        edge.on_message(lambda m: events.append(m)
                        if m.namespace == "jumpdrive/alert" and m.arrived_via else None)
        faults = []
        master.subscribe_events("_bus/fault", lambda n, t, d: faults.append(d))

        hub.sever_all()
        assert _wait(lambda: not link.is_connected and hub.session_count == 0)
        master.publish_event("jumpdrive/alert", "e1", data={"n": 1}, source="sensor")
        master.publish_event("jumpdrive/alert", "e2", data={"n": 2}, source="sensor")
        master.publish_state("jumpdrive/print", "go", source="panel")

        down = [d for d in faults if d.get("reason") == "link-down"]
        assert [(d["namespace"], d["peer_id"]) for d in down] == [("jumpdrive/print", "edge-x")]

        assert _wait(lambda: link.is_connected and len(events) == 2)
        master.publish_event("jumpdrive/alert", "e3", data={"n": 3}, source="sensor")
        assert _wait(lambda: len(events) == 3)

        assert [(m.event_type, m.data.get("replayed")) for m in events] == [
            ("e1", True), ("e2", True), ("e3", None)]
        assert all(m.source == "sensor" for m in events)
        assert hub.events_dropped == 0 and hub.events_age_refused == 0
    finally:
        edge.stop()
        master.stop()


class _GatedSock:
    """A socket whose first sendall blocks until released, so a frame queued
    behind it waits a known time."""

    def __init__(self):
        self.sent = []
        self.gate = threading.Event()
        self._first = True

    def sendall(self, data):
        if self._first:
            self._first = False
            self.gate.wait(2.0)
        self.sent.append(data)

    def recv(self, n):
        time.sleep(3600)
        return b""

    def close(self):
        pass


def _frame(raw: bytes) -> dict:
    (ln,) = struct.unpack(">I", raw[:4])
    return json.loads(raw[4:4 + ln].decode())


def test_ttl_ms_is_reduced_by_the_time_a_frame_waited_in_the_send_queue():
    sock = _GatedSock()
    conn = MuxConn(sock, on_frame=lambda c, f: None, name="ttl")
    conn.start()
    try:
        conn.send({"ch": "state", "n": 0})                 # blocks the writer
        time.sleep(0.05)
        conn.send({"ch": "state", "n": 1, "ttl_ms": 1000})
        conn.send({"ch": "state", "n": 2})
        time.sleep(0.3)
        sock.gate.set()
        assert _wait(lambda: len(sock.sent) == 3, timeout=3.0)
        conn.send({"ch": "state", "n": 3, "ttl_ms": 1000})
        assert _wait(lambda: len(sock.sent) == 4, timeout=3.0)
    finally:
        conn.close()
    frames = [_frame(raw) for raw in sock.sent]
    waited, plain, prompt = frames[1], frames[2], frames[3]
    assert 0 <= waited["ttl_ms"] <= 750, waited
    assert "ttl_ms" not in plain
    assert prompt["ttl_ms"] >= 900, prompt


def test_a_message_stamped_as_arrived_over_a_peer_transport_never_goes_back_over_it():
    """REQ-PEER-NO-ECHO-ACROSS-SESSION, the structural rule, read from arrived_via: a
    message stamped as arrived over this link (or, at a hub, over one of its sessions)
    is not carried by it; one stamped by another transport is (the control)."""
    from composebus.transport import BusMessage, MessageType

    link = PeerLink("127.0.0.1", 1, ["jumpdrive/*"], peer_id="edge", auto_reconnect=False)

    def msg(arrived_via):
        return BusMessage(namespace="jumpdrive/s1", type=MessageType.STATE, value="v",
                          source="panel", arrived_via=arrived_via)

    assert link.send(msg("edge")) is False
    assert link._buffer.drain() == []
    assert link.send(msg("can:7")) is True           # down, so held: another route's copy
    assert [f["ns"] for f in link._buffer.drain()] == ["jumpdrive/s1"]

    hub = PeerHub(peer_id="hub")
    assert hub.send(msg("")) is True                 # the control: a local publish is carried
    assert hub.send(msg("hub:edge-a")) is False
    assert hub.send(msg("hub")) is False
