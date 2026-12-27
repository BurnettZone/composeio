"""Spec 108, REQ-MEDIA-DEMAND: a producer sends frames only while someone wants them."""
from __future__ import annotations

import json
import threading
import time
import types

import pytest

from .conftest import (MEDIA_RATE, GOLDEN, App, HeldWhileWritten, RawWatcher,
                       assert_rising_and_distinct, wait_until)

NS = "mltest/camera/feed/porch/stream"


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def _two_bus_description():
    from composeio.media import MediaDescriptor
    d = json.loads((GOLDEN / "golden-description.json").read_text())
    v360 = dict(d["variants"][0], id="v360", width=360, height=360)
    d["variants"].insert(1, v360)
    return MediaDescriptor.parse(d)


def _bus():
    from composebus.bus import ComposeIOBus
    b = ComposeIOBus(bus_id="demand-test")
    b.start(announce_time=False)
    return b


def _lapse_run(refresh: bool):
    from composebus.media import InProcessMediaLane, media_topic, InProcessMediaLaneOptions
    from composeio.media import DemandPublisher, DemandTracker, DemandPublisherOptions
    mono = FakeClock(100.0)
    wall = FakeClock(1798148400.0)
    bus = _bus()
    lane = InProcessMediaLane(MEDIA_RATE, options=InProcessMediaLaneOptions(monotonic=mono))
    lane.start()
    wire = []
    lane.hub.tap(media_topic("camera", "v640"), wire.append)
    tracker = DemandTracker(bus, NS, _two_bus_description(), monotonic=mono)
    pub = DemandPublisher(bus, NS, "sub1", "v640",
                          options=DemandPublisherOptions(wall=wall, monotonic=mono))
    pub.start(run_thread=False)                    # the record arrives at time 0
    passed = []
    for second in range(0, 21):                    # a frame offered each second
        mono.t = 100.0 + second
        wall.t = 1798148400.0 + second
        if refresh:
            pub.poll()                             # refreshes every 5 seconds
        if tracker.gate("v640"):
            lane.publish_media("camera", "v640", b"\xff\xd8\xff\xd9", capture_ms=1)
            passed.append(second)
    out = (passed, tracker.skipped_no_demand, len(wire))
    pub.stop()
    tracker.close()
    lane.stop()
    bus.stop()
    return out


def test_scen_media_demand_lapses_at_15_seconds():
    """SCEN-MEDIA-DEMAND-LAPSES-AT-15-SECONDS."""
    passed, skipped, on_wire = _lapse_run(refresh=False)
    assert passed == list(range(0, 15))            # 14 seconds still passes, 15 does not
    assert skipped == 6 and on_wire == 15
    # the control: refreshed every 5 seconds, frames pass throughout
    passed2, skipped2, on_wire2 = _lapse_run(refresh=True)
    assert passed2 == list(range(0, 21)) and skipped2 == 0 and on_wire2 == 21


def test_scen_media_demand_per_variant():
    """SCEN-MEDIA-DEMAND-PER-VARIANT."""
    from composeio.media import DemandPublisher, DemandTracker, DemandPublisherOptions
    mono = FakeClock(0.0)
    wall = FakeClock(1798148400.0)
    bus = _bus()
    tracker = DemandTracker(bus, NS, _two_bus_description(), monotonic=mono)
    a = DemandPublisher(bus, NS, "sub-a", "v640",
                        options=DemandPublisherOptions(wall=wall, monotonic=mono))
    b = DemandPublisher(bus, NS, "sub-b", "v360",
                        options=DemandPublisherOptions(wall=wall, monotonic=mono))
    a.start(run_thread=False)
    b.start(run_thread=False)
    flows = {}
    for second in range(0, 31):
        mono.t = float(second)
        wall.t = 1798148400.0 + second
        a.poll()                                   # a keeps refreshing
        if second < 5:
            b.poll()                               # b stops refreshing after its first record
        flows[second] = {v for v in ("v640", "v360") if tracker.gate(v)}
    assert flows[0] == flows[14] == {"v640", "v360"}
    assert flows[15] == flows[30] == {"v640"}      # 15 seconds after b's last record
    # a demand naming an id the description does not hold is ignored and counted; so is one
    # naming a variant that is not a bus-lane variant (http-mjpeg pulls on its own)
    before = tracker.ignored_demand
    bus.publish_state(f"{NS}/demand/sub-c", {"variant": "v999", "until": wall.t + 15})
    bus.publish_state(f"{NS}/demand/sub-d", {"variant": "mjpeg", "until": wall.t + 15})
    bus.publish_state(f"{NS}/demand/sub-e", {"variant": "v640", "until": "soon"})
    bus.publish_state(f"{NS}/demand/sub-f", {"variant": "v640", "until": 1.0, "x": 1})
    assert tracker.ignored_demand == before + 4
    assert tracker.gate("v999") is False and tracker.gate("mjpeg") is False
    # the control: a well-formed record for v360 brings v360 back
    bus.publish_state(f"{NS}/demand/sub-g", {"variant": "v360", "until": wall.t + 15})
    assert tracker.gate("v360") is True
    for p in (a, b):
        p.stop()
    tracker.close()
    bus.stop()


def test_demand_record_rules():
    """IF-MEDIA-DEMAND: the subscriber id and the variant are checked at the publisher;
    the record is exactly {variant, until} with until = publish time + 15."""
    import pytest
    from composeio.media import DemandPublisher, parse_demand, DemandPublisherOptions
    bus = _bus()
    for sid in ("", "Sub", "a" * 33, "a/b"):
        with pytest.raises(ValueError, match="subscriber_id"):
            DemandPublisher(bus, NS, sid, "v640")
    with pytest.raises(ValueError, match="variant"):
        DemandPublisher(bus, NS, "sub1", "V640")
    wall = FakeClock(1798148400.0)
    p = DemandPublisher(bus, NS, "sub_1-a", "v640",
                        options=DemandPublisherOptions(wall=wall, monotonic=FakeClock(0.0)))
    p.start(run_thread=False)
    rec = bus.get_state(f"{NS}/demand/sub_1-a")
    assert rec == {"variant": "v640", "until": 1798148415.0}
    assert parse_demand(rec) == ("v640", 1798148415.0)
    for bad in ({"variant": "v640"}, {"variant": "v640", "until": float("nan")},
                {"variant": "v640", "until": -1}, {"variant": "v640", "until": True},
                {"variant": "x" * 33, "until": 1.0}, "v640", None):
        assert parse_demand(bad) is None, bad
    p.stop()
    bus.stop()


def _gated_source(stop, tracker, lane, src):
    """30 frames a second per variant, each offered to ``tracker.gate`` and sent if it passes.
    ``src`` records it: ``offered`` (a count), ``sent`` (per variant) and ``trace``, a
    (variant, passed) pair for every offer, in order. Each frame's bytes are its own (they
    carry the offer's number), so a frame that arrives twice can be told. ``wanted`` records,
    per offer, whether the tracker held a live demand for it just before the gate was asked."""
    start, i = time.monotonic(), 0
    while not stop.is_set():
        for v in ("v640", "v360"):
            src.offered += 1
            wanted = tracker.wanted(v)
            passed = tracker.gate(v)
            src.trace.append((v, passed))
            src.wanted.append(wanted and not passed)
            if passed:
                body = src.offered.to_bytes(4, "little") + bytes(496)
                lane.publish_media("test", v, b"\xff\xd8" + body + b"\xff\xd9",
                                   capture_ms=int(time.time() * 1000))
                src.sent[v] += 1
        i += 1
        delay = start + i / 30 - time.monotonic()
        if delay > 0:
            stop.wait(delay)


def _check_frames_under_demand(lane, watcher, src, t_demand):
    """The with-demand half of SCEN-MEDIA-DEMAND-NO-DEMAND-NO-FRAMES, once the source has
    stopped: what the gate and the lane control, never a count a machine must reach."""
    from composebus.media import unpack_frame
    lane.discard_held("test", "v640")              # a frame still held is counted shed
    c = lane.counters()
    published = lane.published_count("test", "v640")
    assert wait_until(lambda: len(watcher.snapshot()) >= published, 10)
    got = watcher.snapshot()
    topics = {m[0] for m in got}
    assert topics == {"_media/test/v640"}, topics   # v640 only, never v360
    assert src.sent["v360"] == 0
    # the gate: once it passed a v640 frame it passed every later one (the refresh holds)
    v640 = [ok for v, ok in src.trace[src.before:] if v == "v640"]
    assert True in v640, "no v640 frame passed the gate with demand present"
    first = v640.index(True)
    assert all(v640[first:]), f"the gate closed under demand: {v640[first:].count(False)}"
    refused = sum(src.wanted[src.before:])
    assert refused == 0, f"the gate refused {refused} offers the tracker held a live demand for"
    # the lane: every frame the gate passed was published or shed, and none failed
    assert c["send_failed"] == 0, c
    assert published + c["shed"] == src.sent["v640"], (published, c, src.sent)
    # every frame the lane published reached the watcher, once, in order
    assert len(got) == published, (len(got), published)
    frames = [unpack_frame(m[1]) for m in got]
    assert_rising_and_distinct([(f.sequence, f.data) for f in frames])
    # the first one soon after the demand. Whether frames then kept coming is the lane's hold
    # rule (HeldWhileWritten, in the test), not a count of frames in each second, which is the
    # machine's: one such second went empty with 296 published and 0 shed on a loaded machine
    t_first = got[0][4]
    assert t_first - t_demand < 5.0, f"the first frame came {t_first - t_demand:.1f} s late"


def test_scen_media_demand_no_demand_no_frames(media_broker):
    """SCEN-MEDIA-DEMAND-NO-DEMAND-NO-FRAMES, on a real broker (20 seconds).

    With demand, what is checked is what the gate and the lane control, not how many frames a
    machine moves in 10 s: from the first frame the gate passes, it passes every v640 offer;
    the gate refuses no offer while the tracker holds a live demand for it; every frame it
    passed is published or shed by the lane (newest wins down to the network) and none fails;
    the lane holds a frame back only while paho has not written the one before it (the floor
    of liveness, with no rate in it); the watcher holds exactly the frames the lane published,
    all v640, with strictly rising sequences and no frame's bytes twice; and the first arrives
    within 5 s of the demand. The old count of ``>= 240`` judged the machine: on CI's macOS runner
    it failed with 219 (run 51892217126). That log has no shed or published count; on a
    machine slowed on purpose (not the runner) the gate passed every v640 offer and the lane
    shed and counted what it did not publish."""
    from composeio.media import DemandPublisher, DemandTracker, DemandPublisherOptions
    from composeio.media_lane_mqtt import MQTTMediaLane
    broker = media_broker()
    producer = App(broker.port, "mltest-producer")
    subscriber = App(broker.port, "mltest-subscriber")
    lane = MQTTMediaLane.for_transport(producer.t, media_bytes_per_s=MEDIA_RATE)
    lane.start()
    watcher = RawWatcher(broker.port, "_media/test/#")
    tracker = DemandTracker(producer.bus, NS, _two_bus_description())
    stop = threading.Event()
    src = types.SimpleNamespace(sent={"v640": 0, "v360": 0}, offered=0, trace=[], wanted=[],
                                before=0)
    th = threading.Thread(target=_gated_source, args=(stop, tracker, lane, src),
                          daemon=True)                 # 30 frames a second per variant
    held = HeldWhileWritten(lane)
    try:
        lane.open("test")
        assert wait_until(lambda: lane.is_connected("test"), 10)
        th.start()
        time.sleep(10.0)
        assert watcher.snapshot() == [], \
            "a frame reached the broker with no demand"
        # every frame the source offered was skipped and counted (both variants, 10 s at 30/s)
        skipped, n_offered = tracker.skipped_no_demand, src.offered
        assert n_offered - 1 <= skipped <= n_offered      # the source runs on: one in flight
        assert src.sent == {"v640": 0, "v360": 0}
        assert tracker.skipped_no_demand >= 2 * 30 * 9
        src.before = len(src.trace)
        pub = DemandPublisher(subscriber.bus, NS, "sub1", "v640")
        pub.start()                                # refreshed every 5 seconds by its thread
        t_demand = time.monotonic()
        time.sleep(10.0)
        stop.set()                                 # the source stops: nothing more is offered
        th.join(5)
        _check_frames_under_demand(lane, watcher, src, t_demand)
        held.check()
        pub.stop()
    finally:
        stop.set()
        th.join(5)
        watcher.close()
        tracker.close()
        lane.stop()
        producer.stop()
        subscriber.stop()


def test_a_stopped_demand_record_expires_at_the_broker(media_broker):
    """No zero-length clear: the subscriber declares its demand name with
    refresh_interval 5, so MQTTTransport's MQTT 5 message expiry (3 x the interval = 15 s) drops
    the retained record at the broker 15 s after the last refresh. A clean stop only stops
    refreshing. Here the declaration is made AFTER the bus started (the usual case), and the
    broker is asked 16 s after the stop. The control: a second subscriber that keeps refreshing
    still has its record at the broker."""
    from composeio.media import DemandPublisher, DemandPublisherOptions
    broker = media_broker()
    app = App(broker.port, "mltest-demand-exp")
    stopping = DemandPublisher(app.bus, NS, "gone", "v640")
    staying = DemandPublisher(app.bus, NS, "kept", "v640")

    def retained_now():
        w = RawWatcher(broker.port, f"composeio/+/{NS}/demand/#", client_id="mltest-late")
        time.sleep(1.0)
        got = {m[0].rsplit("/", 1)[-1]: m for m in w.snapshot() if m[3] == 1}
        w.close()
        return got

    try:
        stopping.start()
        staying.start()
        time.sleep(0.5)
        assert set(retained_now()) == {"gone", "kept"}
        stopping.stop()                            # a clean stop: no more refreshes
        stopped_at = time.monotonic()
        time.sleep(max(0.0, 16.0 - (time.monotonic() - stopped_at)))
        after = retained_now()
        assert "gone" not in after, "the stopped record outlived its 15 s expiry at the broker"
        assert "kept" in after                     # the control
        # and the broker was told the expiry: the envelope carries exp 15, not the 24 h horizon
        assert json.loads(after["kept"][1])["exp"] == 15
    finally:
        stopping.stop()
        staying.stop()
        app.stop()


def test_a_record_under_a_bad_subscriber_name_is_ignored_and_counted():
    """REQ-MEDIA-DEMAND: the name is 1 to 32 characters from [a-z0-9_-]."""
    from composeio.media import DemandTracker

    class _Records:
        def subscribe_pattern(self, pattern, callback):
            self.deliver = callback

        def unsubscribe_pattern(self, *a):
            pass

    bus = _Records()
    tracker = DemandTracker(bus, "s", _two_bus_description(), monotonic=lambda: 100.0)
    variant = sorted(tracker._bus_variants)[0]
    record = {"variant": variant, "until": 1e9}
    for bad in ("Display1", "x" * 33, "a b"):
        bus.deliver(f"s/demand/{bad}", record, None)
    assert tracker.counters()["ignored_demand"] == 3 and not tracker.wanted(variant)
    bus.deliver("s/demand/display1", record, None)                      # the control
    assert tracker.wanted(variant) and tracker.counters()["ignored_demand"] == 3


@pytest.mark.parametrize("bad", [-5.0, float("nan"), float("inf")])
def test_a_demand_publisher_refuses_a_bad_clock(bad):
    """A clock giving a negative or non-finite time publishes nothing; a good one does."""
    from composeio.media import DemandPublisher, DemandPublisherOptions
    bus = _bus()
    now = FakeClock(bad)
    p = DemandPublisher(bus, NS, "sub1", "v640",
                        options=DemandPublisherOptions(wall=now, monotonic=FakeClock(0.0)))
    try:
        with pytest.raises(ValueError, match="wall"):
            p.start(run_thread=False)
        assert not isinstance(bus.get_state(f"{NS}/demand/sub1"), dict)
        now.t = 0.0                                          # the control: a good clock
        p.start(run_thread=False)
        assert bus.get_state(f"{NS}/demand/sub1") == {"variant": "v640", "until": 15.0}
    finally:
        p.stop()
        bus.stop()
