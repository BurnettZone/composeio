"""Spec 108, the lane interface: a variant waiting on its network
does not stop the pump for the others; a publish or a subscribe that races ``stop()`` is refused
and reaches no network.

The lanes are a small in-memory subclass of ``MediaLaneTransport`` (``_Wire``) given an explicit
link, so each test runs the same code path on every tree and fails on behaviour.
"""
from __future__ import annotations

import dataclasses
import threading
import time

import pytest

from composebus.media import MediaFrameTooLarge, pack_frame
from composebus.transport_contract import LINK_IN_PROCESS


def _media_link(budget):
    return dataclasses.replace(LINK_IN_PROCESS, carried_kinds=frozenset({"media"}),
                               media_bytes_per_s=budget)


def _wire(budget=1e9, ready=None):
    from composebus.media import MediaLaneTransport

    class _Wire(MediaLaneTransport):
        """A lane whose network is a list; ``ready`` says per variant whether its network
        still holds the frame it was last handed."""

        def __init__(self, link):
            super().__init__(link)
            self.wire, self.subscribed = [], []

        def _ready(self, lane, variant):
            return True if ready is None else ready.get(variant, True)

        def _send(self, lane, variant, payload):
            self.wire.append((variant, payload))
            return True

        def _subscribe(self, lane, variant, offer):
            self.subscribed.append((lane, variant))

        def _unsubscribe(self, lane, variant, offer):
            pass

    return _Wire(_media_link(budget))


def _sent(lane):
    return [v for v, _ in lane.wire]


# ------------------------------------------------- a waiting variant and the pump --------- #

def test_a_variant_waiting_on_its_network_does_not_stop_the_pump_for_another():
    """Both variants wait in the holder; only the second becomes ready. The pump must send it
    and keep the first held. (A pump that stops at the first variant that is not ready, rather
    than passing over it, sends nothing.)"""
    ready = {"big": False, "small": False}
    lane = _wire(ready=ready).start()
    try:
        assert lane.publish_media("c", "big", b"x" * 100, capture_ms=1) is False
        assert lane.publish_media("c", "small", b"y" * 100, capture_ms=1) is False
        assert _sent(lane) == [] and list(lane._held) == [("c", "big"), ("c", "small")]
        ready["small"] = True
        lane.pump()
        assert _sent(lane) == ["small"], "the ready variant waited behind the one that is not"
        assert list(lane._held) == [("c", "big")]
        ready["big"] = True                                # the control: both go once ready
        lane.pump()
        assert _sent(lane) == ["small", "big"] and not lane._held
    finally:
        lane.stop()


# ------------------------------------------------- publish and subscribe racing stop ------ #

def _stop_after_the_first_check(lane):
    """Make ``stop()`` land just after the lane's first ``_require_started`` check passes: the
    moment a publisher thread is preempted between its check and the lane's lock."""
    original = lane._require_started
    fired = []

    def check():
        original()
        if not fired:
            fired.append(True)
            lane.stop()
    lane._require_started = check
    return fired


def test_a_publish_that_races_stop_is_refused_and_reaches_no_network():
    """A publisher passed the started check, then ``stop()`` ran to the end before it took the
    lane's lock. It must be refused with RuntimeError, send nothing, and leave the counters
    whole (offered == published + shed + send_failed)."""
    lane = _wire().start()
    assert lane.publish_media("c", "v", b"a", capture_ms=1) is True     # the control
    fired = _stop_after_the_first_check(lane)
    with pytest.raises(RuntimeError, match="stopped"):
        lane.publish_media("c", "v", b"b", capture_ms=1)
    assert fired and not lane.started
    assert _sent(lane) == ["v"], "a frame reached the network after stop()"
    c = lane.counters()
    assert c["published"] + c["shed"] + c["send_failed"] == 1, c
    with pytest.raises(RuntimeError):                                   # and after it, plainly
        lane.publish_media("c", "v", b"c", capture_ms=1)
    assert _sent(lane) == ["v"]


def test_a_publish_while_stop_is_closing_the_lane_is_refused():
    """``stop()`` marks the lane stopped BEFORE it closes anything: a publish that lands while
    stop() is closing the lane's subscriptions (here, from inside that step) is refused and
    sends nothing. A lane marked stopped only at the end would send it."""
    lane = _wire().start()
    outcome = []

    def unsubscribe(ln, v, offer):                      # runs inside stop(), closing the sub
        try:
            outcome.append(lane.publish_media("c", "v", b"late", capture_ms=1))
        except RuntimeError as exc:
            outcome.append(exc)
    lane._unsubscribe = unsubscribe
    lane.subscribe_media("c", "v", lambda f: None, max_frame_bytes=100)
    lane.stop()
    assert len(outcome) == 1 and isinstance(outcome[0], RuntimeError), outcome
    assert _sent(lane) == [], "a frame was sent while stop() was closing the lane"


def test_a_subscribe_that_races_stop_is_refused_and_reaches_no_network():
    lane = _wire().start()
    fired = _stop_after_the_first_check(lane)
    with pytest.raises(RuntimeError, match="stopped"):
        lane.subscribe_media("c", "v", lambda f: None, max_frame_bytes=100)
    assert fired and lane.subscribed == [], "a subscription reached the network after stop()"
    assert lane._subs == []


def test_the_pump_sends_nothing_once_stop_has_begun():
    """A frame held at stop() is shed, never sent by the lane's timer after stop() began."""
    ready = {"v": False}
    lane = _wire(ready=ready).start()
    lane.publish_media("c", "v", b"x", capture_ms=1)                    # held: not ready
    with lane._lock:
        lane._started = False                                           # stop() has begun
    ready["v"] = True
    time.sleep(0.05)                                                    # ten pump periods
    assert _sent(lane) == []
    with lane._lock:
        lane._started = True
    lane.stop()
    c = lane.counters()
    assert _sent(lane) == [] and c["shed"] == 1 and c["published"] == 0, c


# ------------------------------------------------- stop() is bounded; a closed lane ----------- #

@pytest.mark.parametrize("subscriptions", [1, 3])
def test_stop_returns_within_2_s_when_callbacks_block(subscriptions):
    """REQ-MEDIA-LANE-STOP: 2 seconds in total, however many subscriptions block."""
    release, running = threading.Event(), []

    def blocked(frame):
        running.append(frame)
        release.wait(30)

    lane = _wire().start()
    subs = [lane.subscribe_media("c", f"v{i}", blocked, max_frame_bytes=100)
            for i in range(subscriptions)]
    fine = lane.subscribe_media("c", "ok", lambda f: None, max_frame_bytes=100)
    try:
        frame = pack_frame(1, 1, 0, 0, b"x")
        for sub in subs + [fine]:
            sub.offer(frame)
        deadline = time.monotonic() + 5
        while len(running) < subscriptions and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(running) == subscriptions
        t0 = time.monotonic()
        lane.stop()
        took = time.monotonic() - t0
        assert took < 2.0, f"stop() took {took:.2f} s"
        assert lane.counters()["stuck_callbacks"] == subscriptions, "one per stuck thread"
        assert not fine._thread.is_alive()                  # the control: it ended, uncounted
        lane.stop()
        assert lane.counters()["stuck_callbacks"] == subscriptions
    finally:
        release.set()


def test_a_callback_that_stops_the_lane_is_not_counted_as_stuck():
    lane = _wire().start()
    done = threading.Event()

    def stop_from_inside(frame):
        lane.stop()
        done.set()

    sub = lane.subscribe_media("c", "v", stop_from_inside, max_frame_bytes=100)
    sub.offer(pack_frame(1, 1, 0, 0, b"x"))
    assert done.wait(5)
    assert lane.counters()["stuck_callbacks"] == 0


def test_a_closed_lane_refuses_before_it_looks_at_the_frame():
    link = dataclasses.replace(_media_link(1e9), max_payload_bytes=100)
    lane = _wire().__class__(link).start()
    with pytest.raises(MediaFrameTooLarge):                 # the control: open, it is too large
        lane.publish_media("c", "v", b"x" * 1000, capture_ms=1)
    lane.stop()
    for args, kw in ((("c", "v", b"x" * 1000), {"capture_ms": 1}),
                     (("c", "v", b"x"), {"capture_ms": 1}),
                     (("BAD", "v", b""), {"capture_ms": -1})):
        with pytest.raises(RuntimeError, match="stopped"):
            lane.publish_media(*args, **kw)
    with pytest.raises(RuntimeError, match="stopped"):
        lane.subscribe_media("BAD", "v", None, max_frame_bytes=0)


@pytest.mark.parametrize("present_at", [1.85e16, 1e17, 1e306, 10 ** 400])
def test_a_present_at_the_header_cannot_hold_is_a_bad_argument(present_at):
    """IF-MEDIA-LIBRARY-SURFACE: it raises at its own call, is neither held nor sent, and
    published + shed + send_failed stays every frame offered."""
    ready = {"w": False}
    lane = _wire(ready=ready).start()
    try:
        assert lane.publish_media("c", "v", b"a", capture_ms=1) is True
        for variant in ("v", "w"):                          # would be sent; would be held
            with pytest.raises(ValueError, match="present_at"):
                lane.publish_media("c", variant, b"b", capture_ms=1, present_at=present_at)
        assert not lane._held and lane.last_sequence("c", "w") is None
        assert lane.publish_media("c", "w", b"c", capture_ms=1, present_at=1.8e16) is False
        ready["w"] = True                                   # the control: the largest that fits
        assert lane.publish_media("c", "v", b"d", capture_ms=1) is True
        counters = lane.counters()
        assert _sent(lane) == ["v", "w", "v"]
        assert counters["published"] + counters["shed"] + counters["send_failed"] == 3
    finally:
        lane.stop()


def test_present_at_exactly_at_the_64_bit_boundary_is_refused():
    """2**64 / 1000 seconds is a float whose milliseconds round to exactly 2**64, one past the
    header's largest value: refused at the call, nothing counted."""
    present_at = 2 ** 64 / 1000
    assert int(round(present_at * 1000)) == 2 ** 64
    lane = _wire().start()
    try:
        with pytest.raises(ValueError, match="present_at"):
            lane.publish_media("c", "v", b"a", capture_ms=1, present_at=present_at)
        c = lane.counters()
        assert c["published"] + c["shed"] + c["send_failed"] == 0
        assert lane.last_sequence("c", "v") is None and not lane.wire
    finally:
        lane.stop()
