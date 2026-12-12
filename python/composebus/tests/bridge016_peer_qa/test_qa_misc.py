"""Regression tests from an independent review: attach-time wildcard warnings, pinned absent
attributes, and the stale-session peer-id-in-use lockout (a known risk: the transport has no
liveness probe, so recovery waits for the stale socket to close)."""

from __future__ import annotations

import logging
import time

from composebus.bus import ComposeIOBus
from peer_support import RawEdge, wait_until


def test_peer_transports_warn_at_attach_for_a_wildcard_over_a_protected_name(caplog):
    from composebus.peer.hub import PeerHub
    from composebus.peer.link import PeerLink
    bus = ComposeIOBus(bus_id="b")
    bus.mark_protected("jumpdrive/relay")
    with caplog.at_level(logging.WARNING):
        bus.attach_connector(PeerHub(peer_id="hub", actuation_allow={"edge-a": ["jumpdrive/*"],
                                                                     "edge-b": ["jumpdrive/relay"]}),
                             "global")
        bus.attach_connector(PeerLink("127.0.0.1", 1, ["x/*"], peer_id="edge",
                                      actuation_allow=["*"], auto_reconnect=False), "global")
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    hub_w = [m for m in msgs if "jumpdrive/*" in m and "jumpdrive/relay" in m]
    link_w = [m for m in msgs if "'*'" in m and "jumpdrive/relay" in m]
    assert len(hub_w) == 1, msgs          # the wildcard entry, not the exact one
    assert len(link_w) == 1, msgs


def test_pinned_absent_attributes():
    from composebus.peer.hub import PeerHub
    from composebus.peer.link import PeerLink
    hub = PeerHub(peer_id="hub")
    link = PeerLink("127.0.0.1", 1, [], auto_reconnect=False)
    assert not hasattr(hub, "reconnect_count")       # REQ-PEER-RECONNECT-COUNT: hub has none
    assert not hasattr(hub, "peers") and not hasattr(link, "peers")   # MAY: absent means absent
    for t in (hub, link):
        for n in ("events_dropped", "events_age_refused", "session_failures", "malformed",
                  "present_at_degraded", "version_refused", "last_version_refusal"):
            assert hasattr(t, n), (t, n)
    assert link.tick_failures == 0


def test_stale_session_locks_out_its_peer_id_until_its_socket_closes(lab):
    """A session that is open but silent (as a half-open TCP looks to the hub) keeps its
    peer_id 'live': the real edge with that peer_id is refused peer-id-in-use until the stale
    socket is seen dead. The transport has no liveness probe of its own."""
    master, hub = lab.master()
    stale = RawEdge(hub.port, {"ch": "hello", "token": "", "subs": [], "peer_id": "edge-a",
                               "version": "0.1.6"})
    try:
        assert wait_until(lambda: hub.session_count == 1)
        edge, link = lab.edge(hub.port, ["jumpdrive/*"], wait=False,
                              link_kw={"peer_id": "edge-a", "backoff_initial": 0.1,
                                       "backoff_max": 0.2, "jitter": 0.0})
        time.sleep(3.0)
        assert link.is_connected is False
    finally:
        stale.close()
    assert wait_until(lambda: link.is_connected, timeout=5)   # recovers once the socket dies
