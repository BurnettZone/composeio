"""The scenario clauses that need the transport's named limits: the event buffer
cap (`event_buffer_cap`, REQ-PEER-EVENT-BUFFER-BOUND) and the consumer's event age
limit (`event_max_age_s`, REQ-PEER-EVENT-AGE-LIMIT, REQ-PEER-LINK-DECLARATION).
SCEN-PEER-EVENT-BUFFER-OVERFLOW-DROPS-OLDEST at cap 3, SCEN-PEER-CONSUMER-LIMIT-
TIGHTER-WINS with a 1 s consumer limit, and SCEN-PEER-DECLARATION-READS-BACK at
120 s.
"""

from __future__ import annotations

import time

from composebus.bus import ComposeIOBus
from composebus.peer import PeerHub, PeerLink


def _wait(pred, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def _segment(**link_kw):
    master = ComposeIOBus(bus_id="master")
    hub = PeerHub(peer_id="hub")
    master.attach_connector(hub, "global")
    hub.bind_bus(master)
    master.start(announce_time=False)
    edge = ComposeIOBus(bus_id="edge")
    link = PeerLink("127.0.0.1", hub.port, ["jumpdrive/*"], peer_id="edge",
                    up_patterns=["jumpdrive/*"], jitter=0.0, **link_kw)
    edge.attach_connector(link, "global")
    edge.start(announce_time=False)
    assert link.wait_ready(5.0)
    got = []
    master.on_message(lambda m: got.append(m.event_type)
                      if m.namespace == "jumpdrive/alert" and m.arrived_via else None)
    return master, hub, edge, link, got


def _outage(hub, link):
    hub.sever_all()
    assert _wait(lambda: not link.is_connected)


def test_past_a_cap_of_3_the_oldest_events_are_dropped():
    master, hub, edge, link, got = _segment(event_buffer_cap=3, backoff_initial=1.0)
    try:
        _outage(hub, link)
        for i in range(1, 6):
            edge.publish_event("jumpdrive/alert", f"e{i}", data={}, source="panel")
        assert _wait(lambda: got == ["e3", "e4", "e5"])
        assert link.events_dropped == 2
    finally:
        edge.stop()
        master.stop()


def test_a_consumer_limit_tighter_than_the_namespace_refuses_at_the_sender():
    master, hub, edge, link, got = _segment(event_max_age_s=1, backoff_initial=2.0)
    try:
        edge.ensure_namespace("jumpdrive/alert", event_max_age_s=10)
        _outage(hub, link)
        edge.publish_event("jumpdrive/alert", "held", data={}, source="panel")
        assert _wait(lambda: link.is_connected)
        edge.publish_event("jumpdrive/alert", "live", data={}, source="panel")
        assert _wait(lambda: "live" in got)
        assert got == ["live"]                    # "held" was older than 1 s at replay
        assert link.events_age_refused == 1
    finally:
        edge.stop()
        master.stop()


def test_max_hold_s_reads_back_the_configured_event_age_limit():
    assert PeerLink("127.0.0.1", 1, [], event_max_age_s=120).profile.link.max_hold_s == 120
    assert PeerLink("127.0.0.1", 1, []).profile.link.max_hold_s == 60
    assert PeerHub(event_max_age_s=120).profile.link.max_hold_s == 120
