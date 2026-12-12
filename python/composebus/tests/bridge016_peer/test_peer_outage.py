"""Acceptance tests for the peer transport: the peer link through an outage and a reconnect.

Covers REQ-PEER-COMMAND-FAILS-FAST, REQ-PEER-CRITICAL-DURING-OUTAGE, REQ-PEER-EVENT-REPLAY,
REQ-PEER-EVENT-BUFFER-BOUND, REQ-PEER-EVENT-AGE-LIMIT, REQ-PEER-STATE-SNAPSHOT-ON-RECONNECT,
REQ-PEER-RECONNECT-COUNT and REQ-PEER-TESTS-MOVE-AND-ADAPT (the critical source keying in
critical.py). Scenario ids are quoted in each docstring.

A link is held down by a long initial backoff with no jitter, so the outage window is known.
"""

from __future__ import annotations

import time

from composebus.transport import MessageType

from peer_support import Tape, wait_until


def _sever_and_wait_down(hub, link, seconds=3.0):
    hub.sever_all()
    assert wait_until(lambda: not link.is_connected, timeout=seconds)


def test_scen_command_during_outage_never_arrives(lab):
    """SCEN-PEER-COMMAND-DURING-OUTAGE-NEVER-ARRIVES: during the outage the edge publishes a
    command. PeerLink.send returns False for it, the edge's _bus/fault subscriber receives one
    event with reason link-down and the namespace, the refused-while-down count is 1, and after
    the reconnect the master never receives the command."""
    master, hub = lab.master()
    master.declare_command("jumpdrive/print")
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 3.0, "jitter": 0.0})
    edge.declare_command("jumpdrive/print")
    faults = []
    edge.subscribe_events("_bus/fault", lambda n, t, d: faults.append(d))
    master_tape = Tape(master)
    assert wait_until(lambda: link.is_connected)

    returns = []
    original_send = link.send

    def recording_send(msg):
        result = original_send(msg)
        returns.append(result)
        return result

    link.send = recording_send
    _sever_and_wait_down(hub, link)

    edge.publish_state("jumpdrive/print", "stop", source="panel")
    assert wait_until(lambda: any(d.get("reason") == "link-down" for d in faults), timeout=3.0)
    assert returns == [False]
    down = [d for d in faults if d.get("reason") == "link-down"]
    assert len(down) == 1
    assert down[0].get("namespace") == "jumpdrive/print"
    assert link.refused_while_down == 1

    assert wait_until(lambda: link.is_connected, timeout=15.0)
    time.sleep(0.5)
    assert [m for m in master_tape.arrivals("jumpdrive/print")] == []


def test_scen_critical_write_during_outage(lab):
    """SCEN-PEER-CRITICAL-WRITE-DURING-OUTAGE: a critical write sent while down faults at its
    origin before the reconnect. The _bus/fault subscriber gets one event with reason link-down
    and that cid, silent_clear_count is 0, and the master's acker never receives the write."""
    from composebus.peer.critical import CriticalAckOrigin, CriticalAcker

    master, hub = lab.master()
    received = []
    acker = CriticalAcker(master, "jumpdrive/arm", "arm-acker",
                          handler=lambda ns, value: (received.append(value), "ok")[1])
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 2.0, "jitter": 0.0})
    origin = CriticalAckOrigin(edge, backoff_ms=(50, 200, 1000))
    faults = []
    edge.subscribe_events("_bus/fault", lambda n, t, d: faults.append(d))
    try:
        assert wait_until(lambda: link.is_connected)
        _sever_and_wait_down(hub, link)

        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["arm-acker"],
                                      source="panel")
        assert wait_until(lambda: origin.resolution(cid) is not None, timeout=1.0)
        resolution = origin.resolution(cid)
        assert resolution is not None and resolution != "acked"
        assert link.is_connected is False

        down = [d for d in faults if d.get("reason") == "link-down"]
        assert len(down) == 1
        assert down[0].get("cid") == cid
        assert origin.silent_clear_count == 0

        assert wait_until(lambda: link.is_connected, timeout=15.0)
        time.sleep(0.5)
        assert received == []
    finally:
        origin.close()
        acker.close()


def test_scen_critical_ack_keyed_on_source(lab):
    """SCEN-PEER-CRITICAL-ACK-KEYED-ON-SOURCE: a critical write from source fx-node crosses the
    link with its source unprefixed on the master. The master's acker acknowledges it and the
    origin resolves it acked. No _bus/fault event is published."""
    from composebus.peer.critical import CriticalAckOrigin, CriticalAcker

    master, hub = lab.master()
    received = []
    acker = CriticalAcker(master, "jumpdrive/arm", "arm-acker",
                          handler=lambda ns, value: (received.append(value), "ok")[1])
    master_tape = Tape(master)
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    origin = CriticalAckOrigin(edge)
    faults = []
    edge.subscribe_events("_bus/fault", lambda n, t, d: faults.append(d))
    try:
        assert wait_until(lambda: link.is_connected)
        cid = origin.publish_critical("jumpdrive/arm", "on", ack_from=["arm-acker"],
                                      source="fx-node")
        assert wait_until(lambda: origin.resolution(cid) == "acked", timeout=8.0)

        crit = master_tape.arrivals("jumpdrive/arm")
        assert crit and crit[0].source == "fx-node"
        assert received == ["on"]
        assert faults == []
    finally:
        origin.close()
        acker.close()


def test_scen_outage_events_replayed_and_marked(lab):
    """SCEN-PEER-OUTAGE-EVENTS-REPLAYED-AND-MARKED: after the outage the master receives, in order,
    the held state "a", then e1 and e2 marked replayed, then e3 published live with no replayed
    key."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"up_patterns": ["jumpdrive/*"],
                                   "backoff_initial": 1.5, "jitter": 0.0})
    master_tape = Tape(master)
    assert wait_until(lambda: link.is_connected)
    _sever_and_wait_down(hub, link)

    edge.publish_state("jumpdrive/s1", "a", source="panel")
    edge.publish_event("jumpdrive/alert", "e1", data={}, source="panel")
    edge.publish_event("jumpdrive/alert", "e2", data={}, source="panel")
    assert wait_until(lambda: link.is_connected, timeout=10.0)
    assert wait_until(lambda: any(m.event_type == "e2" for m in master_tape.arrivals()))
    edge.publish_event("jumpdrive/alert", "e3", data={}, source="panel")
    assert wait_until(lambda: any(m.event_type == "e3" for m in master_tape.arrivals()))

    rows = []
    for m in master_tape.arrivals():
        if m.namespace not in ("jumpdrive/s1", "jumpdrive/alert"):
            continue
        label = m.value if m.type == MessageType.STATE else m.event_type
        rows.append((m.namespace, label, m.data.get("replayed")))
    assert rows == [
        ("jumpdrive/s1", "a", None),
        ("jumpdrive/alert", "e1", True),
        ("jumpdrive/alert", "e2", True),
        ("jumpdrive/alert", "e3", None),
    ]
    live = [m for m in master_tape.arrivals("jumpdrive/alert") if m.event_type == "e3"][0]
    assert "replayed" not in live.data


def test_scen_state_sent_once_after_outage(lab):
    """SCEN-PEER-STATE-SENT-ONCE-AFTER-OUTAGE: three writes in an outage a, b, c reach the master
    as one value after the reconnect, "c"."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"backoff_initial": 1.5, "jitter": 0.0})
    values = []
    master.subscribe("jumpdrive/s1", lambda n, new, old: values.append(new))
    assert wait_until(lambda: link.is_connected)
    _sever_and_wait_down(hub, link)

    edge.publish_state("jumpdrive/s1", "a", source="panel")
    edge.publish_state("jumpdrive/s1", "b", source="panel")
    edge.publish_state("jumpdrive/s1", "c", source="panel")
    assert wait_until(lambda: link.is_connected, timeout=10.0)
    assert wait_until(lambda: "c" in values, timeout=8.0)
    time.sleep(0.5)
    assert values == ["c"]


def test_scen_event_buffer_overflow_drops_oldest(lab):
    """SCEN-PEER-EVENT-BUFFER-OVERFLOW-DROPS-OLDEST: past the buffer cap the oldest event is the
    one lost. The cap clause of the scenario (cap 3, events e1 to e5) is not written here.

    Not testable as the scenario is written: the spec gives the event buffer cap as a constructor parameter ("the
    event buffer cap, default 1024") without naming it, so a cap of 3 cannot be set. This test
    runs the same rule at the default cap: 1025 events are published while the link is down, so
    the first is dropped, the master receives e2 to e1025 in order, and events_dropped is 1."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"up_patterns": ["jumpdrive/*"],
                                   "backoff_initial": 2.0, "jitter": 0.0})
    master_tape = Tape(master)
    assert wait_until(lambda: link.is_connected)
    _sever_and_wait_down(hub, link)

    total = 1025
    for i in range(1, total + 1):
        edge.publish_event("jumpdrive/alert", f"e{i}", data={}, source="panel")

    assert wait_until(lambda: any(m.event_type == f"e{total}"
                                  for m in master_tape.arrivals()), timeout=20.0)
    got = [m.event_type for m in master_tape.arrivals("jumpdrive/alert")]
    assert got == [f"e{i}" for i in range(2, total + 1)]
    assert link.events_dropped == 1


def test_scen_event_past_limit_refused(lab):
    """SCEN-PEER-EVENT-PAST-LIMIT-REFUSED: jumpdrive/alert has an age limit of 2 s. An event held
    while the link stays down 3 s is refused at replay: the master does not receive it and
    events_age_refused is 1."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"up_patterns": ["jumpdrive/*"],
                                   "backoff_initial": 3.5, "jitter": 0.0})
    edge.ensure_namespace("jumpdrive/alert", event_max_age_s=2)
    master_tape = Tape(master)
    assert wait_until(lambda: link.is_connected)
    _sever_and_wait_down(hub, link)

    edge.publish_event("jumpdrive/alert", "old", data={}, source="panel")
    time.sleep(3.0)
    assert link.is_connected is False
    assert wait_until(lambda: link.is_connected, timeout=10.0)
    time.sleep(0.5)

    assert [m for m in master_tape.arrivals("jumpdrive/alert") if m.event_type == "old"] == []
    assert link.events_age_refused == 1


def test_scen_consumer_limit_tighter_wins(lab):
    """SCEN-PEER-CONSUMER-LIMIT-TIGHTER-WINS: with the consumer's limit at 30 s, the namespace
    limit of 10 s is the smaller and applies at the sender, so an event held 3 s is replayed and
    delivered.

    Not testable as the scenario is written: the spec gives the consumer event age limit as a PeerLink constructor
    parameter without naming it, so the 1 s clause ("with 1 s the event is refused at the edge
    and never sent") cannot be set up. This test covers the delivery clause with no consumer
    limit set, which is the same as a consumer limit above the namespace's."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"],
                          link_kw={"up_patterns": ["jumpdrive/*"],
                                   "backoff_initial": 3.0, "jitter": 0.0})
    edge.ensure_namespace("jumpdrive/alert", event_max_age_s=10)
    master_tape = Tape(master)
    assert wait_until(lambda: link.is_connected)
    _sever_and_wait_down(hub, link)

    edge.publish_event("jumpdrive/alert", "held", data={}, source="panel")
    time.sleep(3.0)
    assert wait_until(lambda: link.is_connected, timeout=10.0)
    assert wait_until(lambda: any(m.event_type == "held"
                                  for m in master_tape.arrivals("jumpdrive/alert")),
                      timeout=5.0)
    assert link.events_age_refused == 0


def test_scen_reconnect_count_rises_once_per_repair(lab):
    """SCEN-PEER-RECONNECT-COUNT-RISES-ONCE-PER-REPAIR: three drops, each repaired, make a
    reconnect_count of 3; the link is connected and the hub holds one session."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"backoff_initial": 0.05})
    assert wait_until(lambda: link.is_connected)
    assert link.reconnect_count == 0

    for expected in (1, 2, 3):
        hub.sever_all()
        assert wait_until(lambda: link.reconnect_count == expected and link.is_connected,
                          timeout=10.0)

    assert link.reconnect_count == 3
    assert link.is_connected is True
    assert hub.session_count == 1
