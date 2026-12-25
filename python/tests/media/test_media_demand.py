"""Spec 108, REQ-MEDIA-DEMAND: a producer sends frames only while someone wants them."""
from __future__ import annotations

import json
import threading
import time

import pytest

from .conftest import MEDIA_RATE, GOLDEN, App, RawWatcher, wait_until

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


def _gated_source(stop, tracker, lane, sent, offered):
    """30 frames a second per variant, each offered to ``tracker.gate`` and sent if it passes."""
    start, i = time.monotonic(), 0
    while not stop.is_set():
        for v in ("v640", "v360"):
            offered[0] += 1
            if tracker.gate(v):
                lane.publish_media("test", v, b"\xff\xd8" + bytes(500) + b"\xff\xd9",
                                   capture_ms=int(time.time() * 1000))
                sent[v] += 1
        i += 1
        delay = start + i / 30 - time.monotonic()
        if delay > 0:
            stop.wait(delay)


def test_scen_media_demand_no_demand_no_frames(media_broker):
    """SCEN-MEDIA-DEMAND-NO-DEMAND-NO-FRAMES, on a real broker (20 seconds)."""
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
    sent = {"v640": 0, "v360": 0}
    offered = [0]
    th = threading.Thread(target=_gated_source, args=(stop, tracker, lane, sent, offered),
                          daemon=True)                 # 30 frames a second per variant
    try:
        lane.open("test")
        assert wait_until(lambda: lane.is_connected("test"), 10)
        th.start()
        time.sleep(10.0)
        assert watcher.snapshot() == [], \
            "a frame reached the broker with no demand"
        # every frame the source offered was skipped and counted (both variants, 10 s at 30/s)
        skipped, n_offered = tracker.skipped_no_demand, offered[0]
        assert n_offered - 1 <= skipped <= n_offered      # the source runs on: one in flight
        assert sent == {"v640": 0, "v360": 0}
        assert tracker.skipped_no_demand >= 2 * 30 * 9
        pub = DemandPublisher(subscriber.bus, NS, "sub1", "v640")
        pub.start()                                # refreshed every 5 seconds by its thread
        time.sleep(10.0)
        got = watcher.snapshot()
        topics = {m[0] for m in got}
        assert topics == {"_media/test/v640"}, topics   # v640 only, never v360
        assert len(got) >= 30 * 8                  # about 10 s of frames at 30 a second
        assert sent["v360"] == 0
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
