"""Spec 108, the lane's budget and holder: a budget of 0 is refused at start; the in-process
lane's constructor requires its budget; newest wins down to the network, and a waiting variant
holds up no other; a frame still held at ``stop()`` is counted.

The behavioural tests build their lanes on a small in-memory subclass of
``MediaLaneTransport`` (``_Wire``) given an explicit link, so each one fails on behaviour, not on
a constructor. The surface tests read the spec's names (IF-MEDIA-LIBRARY-SURFACE,
CMP-MEDIA-LANE-IN-PROCESS).
"""
from __future__ import annotations

import dataclasses
import random
import threading
import time

import pytest

from composebus.transport_contract import LINK_IN_PROCESS


def _media_link(budget):
    return dataclasses.replace(LINK_IN_PROCESS, carried_kinds=frozenset({"media"}),
                               media_bytes_per_s=budget)


def _wire_class():
    from composebus.media import MediaLaneTransport

    class _Wire(MediaLaneTransport):
        """A lane whose network is a list. ``open`` False makes its network hold the last
        frame it was handed (the socket has not taken it yet), as a slow TCP link does."""

        def __init__(self, link, **kw):
            super().__init__(link, **kw)
            self.wire = []
            self.open = True

        def _ready(self, lane, variant):
            return self.open

        def _send(self, lane, variant, payload):
            self.wire.append(payload)
            return True

        def _subscribe(self, lane, variant, offer):
            pass

        def _unsubscribe(self, lane, variant, offer):
            pass

    return _Wire


# ---------------------------------------------------------------- budget 0 ------------- #

def test_a_budget_of_zero_is_refused_at_start_and_sends_nothing():
    """media_bytes_per_s 0 means the link carries no media; require_media_link refuses it at
    start (a lane that took 0 as a budget would start and send one frame a second)."""
    from composebus.media import MediaRouteRefused, require_media_link
    wire = _wire_class()
    with pytest.raises(MediaRouteRefused, match="media_bytes_per_s 0"):
        require_media_link(_media_link(0), name="the test link")
    now = [0.0]
    lane = wire(_media_link(0), monotonic=lambda: now[0])
    with pytest.raises(MediaRouteRefused, match="carries no media"):
        lane.start()
    for i in range(5):
        now[0] = i * 1.5
        with pytest.raises(RuntimeError):
            lane.publish_media("cam", "v640", b"x" * 1000, capture_ms=1)
    assert lane.wire == []
    # the control: the smallest positive budget starts and carries a frame
    ok = wire(_media_link(1.0), monotonic=lambda: now[0]).start()
    assert ok.publish_media("cam", "v640", b"x", capture_ms=1) is True
    assert len(ok.wire) == 1
    ok.stop()


# ---------------------------------------------------------------- the surface ---------- #

def test_the_in_process_lane_requires_its_budget_and_has_no_link_constant():
    """InProcessMediaLane(media_bytes_per_s, clock); no LINK_IN_PROCESS_MEDIA;
    ValueError naming the budget when it is left out; connect_failures 0 in process."""
    import composebus.media as m
    assert not hasattr(m, "LINK_IN_PROCESS_MEDIA")
    with pytest.raises(ValueError, match="media_bytes_per_s"):
        m.InProcessMediaLane()
    with pytest.raises(ValueError, match="clock"):
        m.InProcessMediaLane(1.0, "not callable")
    with pytest.raises(ValueError, match="media_bytes_per_s"):
        m.InProcessMediaLane(-1.0)
    lane = m.InProcessMediaLane(250000.0, lambda: 1798148400.0)
    assert lane.link == _media_link(250000.0)
    lane.start()
    assert lane.counters() == {"published": 0, "shed": 0, "send_failed": 0,
                               "stuck_callbacks": 0, "connect_failures": 0}
    got = []
    sub = lane.subscribe_media("cam", "v640", got.append, max_frame_bytes=100)
    lane.publish_media("cam", "v640", b"x", capture_ms=1798148399900)
    assert sub.wait_idle()
    assert [f.age_ms for f in got] == [100]           # age is judged by the given clock
    lane.stop()
    # a budget of None is built (it is a declared unknown) and refused at start
    with pytest.raises(m.MediaRouteRefused, match="None"):
        m.InProcessMediaLane(None).start()


# ---------------------------------------------------------------- newest to the socket - #

def test_newest_wins_down_to_the_network():
    """At most one frame per variant handed to the network and not yet sent; a newer frame
    replaces a waiting one and counts shed (the fault: every frame handed on)."""
    from composebus.media import unpack_frame
    lane = _wire_class()(_media_link(1e9)).start()
    assert lane.publish_media("cam", "v640", b"first", capture_ms=1) is True
    lane.open = False                                   # the socket has not taken it yet
    for i in range(10):
        assert lane.publish_media("cam", "v640", b"n%d" % i, capture_ms=1) is False
    assert len(lane.wire) == 1
    assert lane.counters()["shed"] == 9                 # one waits, nine were replaced
    lane.open = True
    lane.pump()
    assert [unpack_frame(p).data for p in lane.wire] == [b"first", b"n9"]
    c = lane.counters()
    assert c["published"] + c["shed"] + c["send_failed"] == 11
    lane.stop()


def test_a_waiting_variant_does_not_hold_up_another():
    lane = _wire_class()(_media_link(1e9))
    ready = {"v640": True, "v360": True}
    lane._ready = lambda ln, v: ready[v]
    lane.start()
    ready["v640"] = False
    lane.publish_media("cam", "v640", b"a", capture_ms=1)
    assert lane.publish_media("cam", "v360", b"b", capture_ms=1) is True
    assert len(lane.wire) == 1
    lane.stop()


# ---------------------------------------------------------------- stop counts ---------- #

def test_a_frame_held_at_stop_is_counted():
    """offered == published + shed + send_failed after stop() (the fault: the frame held at
    stop vanishes, 10 offered, 1 published + 8 shed = 9)."""
    now = [0.0]
    lane = _wire_class()(_media_link(100000.0), monotonic=lambda: now[0]).start()
    for _ in range(10):
        lane.publish_media("cam", "v640", b"x" * 60000, capture_ms=1)
    lane.stop()
    c = lane.counters()
    assert c["published"] == 1
    assert c["published"] + c["shed"] + c["send_failed"] == 10


def test_the_budget_window_counts_the_header():
    """REQ-MEDIA-OVER-BUDGET-AND-OVERSIZE: the window counts the payload, header and codec
    bytes. Budget 1000: two frames of 472 codec bytes are 2 x 500 on the wire, so a third of
    one byte is held. Counting codec bytes only (944) would send it."""
    from composebus.media import InProcessMediaLane, InProcessMediaLaneOptions
    now = [0.0]
    lane = InProcessMediaLane(1000, options=InProcessMediaLaneOptions(
        monotonic=lambda: now[0])).start()
    try:
        assert lane.publish_media("cam", "a", b"\xff" * 472, capture_ms=1) is True
        assert lane.publish_media("cam", "b", b"\xff" * 472, capture_ms=1) is True
        assert lane.publish_media("cam", "c", b"\xff", capture_ms=1) is False     # held
        now[0] = 1.0
        lane.pump()
        assert lane.counters()["published"] == 3                                   # the control
    finally:
        lane.stop()


def test_discard_held_drops_only_the_held_frame_and_counts_it_shed():
    """The holder's frame of one (lane, variant) is withdrawn; another variant's stays; the
    counters still cover every frame offered."""
    lane = _wire_class()(_media_link(1e9)).start()
    assert lane.publish_media("cam", "a", b"sent", capture_ms=1) is True
    assert lane.discard_held("cam", "a") is False            # nothing held
    lane.open = False
    lane.publish_media("cam", "a", b"held", capture_ms=1)
    lane.publish_media("cam", "b", b"other", capture_ms=1)
    assert lane.discard_held("cam", "a") is True
    assert lane.discard_held("cam", "a") is False
    lane.open = True
    lane.pump()
    c = lane.counters()
    assert len(lane.wire) == 2 and c["published"] == 2 and c["shed"] == 1
    assert c["published"] + c["shed"] + c["send_failed"] == 3
    lane.stop()


def test_discard_held_racing_the_pump_is_published_or_shed_never_both_never_neither():
    """``discard_held`` on one thread while the pump sends the held frame: every time exactly one
    of the two has it, and the return value says which."""
    seen = set()
    for _ in range(120):
        lane = _wire_class()(_media_link(1e9)).start()
        lane.open = False
        lane.publish_media("cam", "v", b"x", capture_ms=1)
        res = {}
        t = threading.Thread(target=lambda: (time.sleep(random.random() * 0.012),
                                             res.setdefault("r", lane.discard_held("cam", "v"))))
        t.start()
        time.sleep(random.random() * 0.010)
        lane.open = True
        t.join(5)
        time.sleep(0.03)
        lane.pump()
        c = lane.counters()
        lane.stop()
        assert c["published"] + c["shed"] + c["send_failed"] == 1, c
        assert c["published"] == len(lane.wire), (c, len(lane.wire))
        assert (c["shed"] == 1) == res["r"], (c, res)
        seen.add("shed" if c["shed"] else "published")
    assert seen == {"shed", "published"}, f"the race never went both ways: {seen}"
