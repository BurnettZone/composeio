"""Spec 108 on a real broker: the MQTT lane (CMP-MEDIA-LANE-MQTT).

REQ-MEDIA-LANE-CONNECTION, REQ-MEDIA-FRAME-DELIVERY (the second process),
REQ-MEDIA-CONTROL-LANE-LATENCY, and the optional-layer rule (a bus that never opens a lane is
unchanged). Frames on `_media/test/...`; bus state under `mltest/`.
"""
from __future__ import annotations

import json
import os
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from .conftest import MEDIA_RATE, App, HeldWhileWritten, RawWatcher, wait_until

HERE = Path(__file__).parent
SLOW = os.environ.get("COMPOSEIO_MEDIA_SLOW") == "1"


def _frame(i: int, size: int = 32768) -> bytes:
    from ._media_peer import frame_bytes
    return frame_bytes(i, size)


# --------------------------------------------------------------------------- #
# REQ-MEDIA-LANE-CONNECTION
# --------------------------------------------------------------------------- #

def test_scen_media_lane_connection_own_socket(media_broker):
    """SCEN-MEDIA-LANE-CONNECTION-OWN-SOCKET."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    app = App(broker.port, "mltest-own")
    other = App(broker.port, "mltest-other")
    watcher = RawWatcher(broker.port, "#")
    lane = MQTTMediaLane.for_transport(app.t, media_bytes_per_s=MEDIA_RATE)
    lane.start()
    got = []
    sub = lane.subscribe_media("test", "v640", got.append, max_frame_bytes=65536)
    try:
        lane.open("test")
        assert wait_until(lambda: lane.is_connected("test"), 10)
        ids = lane.counters()["lanes"]["test"]["clients"]      # one client per role
        pub_id, sub_id = ids["pub"], ids["sub"]
        assert wait_until(lambda: "_media/test/v640" in broker.subscriptions(sub_id), 5)
        assert lane.publish_media("test", "v640", _frame(1, 1000), capture_ms=1) is True
        assert wait_until(lambda: any(m[0] == "_media/test/v640" for m in watcher.snapshot()), 5)

        # the broker lists the app's control client and its lane clients; a lane's id is
        # <control id>-media-<lane>-<pub|sub>-<six hex digits>
        clients = broker.clients()
        assert "mltest-own" in clients and pub_id in clients and sub_id in clients
        for role, cid in (("pub", pub_id), ("sub", sub_id)):
            assert re.fullmatch(rf"mltest-own-media-test-{role}-[0-9a-f]{{6}}", cid), cid
        # the frame: on _media/<lane>/<variant id>, QoS 0, retain 0 (the broker's own log, and
        # what the raw `#` watcher was handed)
        assert broker.publishes(pub_id) == [(0, 0, "_media/test/v640", 1028)]
        frames = [m for m in watcher.snapshot() if m[0] == "_media/test/v640"]
        assert [(m[2], m[3]) for m in frames] == [(0, 0)]
        # the control client's subscription list holds no _media filter, and it published
        # nothing there
        subs = broker.subscriptions("mltest-own")
        assert subs and not any("_media" in s for s in subs), subs
        assert not any("_media" in p[2] for p in broker.publishes("mltest-own"))

        # the control: a message published on the control connection arrives on the control
        # client and not on the lane's
        app.bus.subscribe("mltest/own/x", lambda *a: None)
        time.sleep(0.3)
        other.bus.publish_state("mltest/own/x", {"n": 7})
        assert wait_until(lambda: app.bus.get_state("mltest/own/x") == {"n": 7}, 5)
        assert sub.wait_idle(2)
        lc = lane.counters()["lanes"]["test"]
        assert lc["messages"] == 1 and lc["unrouted"] == 0
        assert [f.sequence for f in got] == [1]
        assert broker.subscriptions(sub_id) == ["_media/test/v640"]
    finally:
        sub.close()
        lane.stop()
        watcher.close()
        app.stop()
        other.stop()


class TcpProxy:
    """A TCP proxy the test can CUT: while cut it is not listening (a connect is refused)."""

    def __init__(self, upstream_port: int):
        self.upstream = upstream_port
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self._conns = []
        self._lock = threading.Lock()
        self._listener = None
        self._stop = threading.Event()
        self._open()
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _open(self):
        ls = socket.socket()
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind(("127.0.0.1", self.port))
        ls.listen(16)
        ls.settimeout(0.1)
        self._listener = ls

    def _accept_loop(self):
        while not self._stop.is_set():
            ls = self._listener
            if ls is None:
                time.sleep(0.02)
                continue
            try:
                c, _ = ls.accept()
            except (socket.timeout, OSError):
                continue
            u = socket.create_connection(("127.0.0.1", self.upstream))
            with self._lock:
                self._conns += [c, u]
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass

    def cut(self):
        ls, self._listener = self._listener, None
        ls.close()
        with self._lock:
            conns, self._conns = self._conns, []
        for s in conns:
            try:
                s.shutdown(socket.SHUT_RDWR)
                s.close()
            except OSError:
                pass

    def restore(self):
        self._open()

    def close(self):
        self._stop.set()
        if self._listener is not None:
            self.cut()


def _tick_and_frame_producer(stop, app, lane, sent_up, sent_down):
    """Every 0.1 s: a control value on the bus and a frame on the lane; the frame's sequence is
    recorded as sent while the lane was up or down."""
    i = 0
    while not stop.is_set():
        i += 1
        app.bus.publish_state("mltest/out/tick", i)
        ok = lane.publish_media("test", "v640", _frame(i, 2000), capture_ms=i)
        seq = lane.last_sequence("test", "v640")
        (sent_up if ok else sent_down).append(seq)
        stop.wait(0.1)


def _assert_a_control_value_in_every_second(arrivals, cut_at, seconds=5):
    for k in range(seconds):
        lo, hi = cut_at + k, cut_at + k + 1
        assert any(lo <= t < hi for t, _ in arrivals), f"no control value in second {k}"


def _assert_no_frame_offered_while_down_arrives(got, sent_down):
    assert sent_down, "nothing was offered while the lane was down"
    received = {f.sequence for f in got}
    assert not (received & set(sent_down)), sorted(received & set(sent_down))


def test_scen_media_lane_connection_outage(media_broker):
    """SCEN-MEDIA-LANE-CONNECTION-OUTAGE: the producer's lane goes through a proxy that is cut
    for 5 seconds; its control connection and the subscriber go straight to the broker."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    proxy = TcpProxy(broker.port)
    app = App(broker.port, "mltest-out-app")
    rx = App(broker.port, "mltest-out-rx")
    lane = MQTTMediaLane("127.0.0.1", proxy.port, media_bytes_per_s=MEDIA_RATE,
                         options=MQTTMediaLaneOptions(client_id="mltest-out-app", reconnect_min_delay_s=0.2, reconnect_max_delay_s=0.5))
    sub_lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=MEDIA_RATE,
                             options=MQTTMediaLaneOptions(client_id="mltest-out-rx"))
    lane.start()
    sub_lane.start()
    got = []
    sub = sub_lane.subscribe_media("test", "v640", got.append, max_frame_bytes=65536)
    arrivals = []
    rx.bus.subscribe("mltest/out/tick", lambda n, v, o: arrivals.append((time.monotonic(), v)))
    stop = threading.Event()
    sent_down, sent_up = [], []
    th = threading.Thread(target=_tick_and_frame_producer,
                          args=(stop, app, lane, sent_up, sent_down), daemon=True)
    try:
        lane.open("test")
        sub_lane.open("test")
        assert wait_until(lambda: lane.is_connected("test") and sub_lane.is_connected("test"), 10)
        time.sleep(0.5)
        th.start()
        assert wait_until(lambda: len(got) >= 5, 5)
        failures_before = lane.counters()["lanes"]["test"]["connect_failures"]
        proxy.cut()
        cut_at = time.monotonic()
        time.sleep(5.0)
        proxy.restore()
        back_at = time.monotonic()
        assert wait_until(lambda: lane.is_connected("test"), 10), "the lane did not come back"
        n_before = len(got)
        assert wait_until(lambda: len(got) >= n_before + 5, 10), "frames did not flow again"
        stop.set()
        th.join(5)
        sub.wait_idle(2)
        # the state values arrived throughout: one at least in every second of the outage
        _assert_a_control_value_in_every_second(arrivals, cut_at)
        # the lane counted failed attempts while it was down
        assert lane.counters()["lanes"]["test"]["connect_failures"] > failures_before
        # no replay: no frame offered while the lane was down ever arrives
        _assert_no_frame_offered_while_down_arrives(got, sent_down)
        assert back_at - cut_at >= 5.0
    finally:
        stop.set()
        sub.close()
        lane.stop()
        sub_lane.stop()
        proxy.close()
        app.stop()
        rx.stop()


# --------------------------------------------------------------------------- #
# REQ-MEDIA-FRAME-DELIVERY: another process
# --------------------------------------------------------------------------- #

def test_scen_media_frame_delivery_second_process(media_broker):
    """SCEN-MEDIA-FRAME-DELIVERY-SECOND-PROCESS: 300 frames of 32768 bytes, at most 30 a second.

    The producer is paced by the lane, not by the clock alone: each frame is offered once the
    one before it is written to the socket (``_ready``) and no sooner than 1/30 s after it, so
    every offer is sent and none is held or shed, on any machine. Paced by the clock alone, a
    machine whose network loop writes 32 KB later than 33 ms has the lane hold the next frame,
    as specified, and the old ``is True`` failed at frame 3 (CI's macOS runner, run
    51892217126). What is checked is the lane's: it holds a frame back only while paho has not
    written the one before it (so a lane that holds on a timer fails at once, however fast the
    machine); all 300 published; and in the second process (it waits for the count the lane
    published) every one received and delivered, none dropped as out of order, with strictly
    rising sequences and each frame's bytes those of its sequence, so a frame sent twice or
    a frame lost and replaced by another fails."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(HERE.parents[1]), env.get("PYTHONPATH", "")])
    child = subprocess.Popen([sys.executable, str(HERE / "_media_peer.py"), str(broker.port),
                              "test", "v640"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env=env)
    lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=MEDIA_RATE,
                         options=MQTTMediaLaneOptions(client_id="mltest-producer-proc"))
    lane.start()
    held = HeldWhileWritten(lane)
    try:
        assert child.stdout.readline().strip() == "READY"
        lane.open("test")
        assert wait_until(lambda: lane.is_connected("test"), 10)
        last = time.monotonic() - 1.0
        for i in range(1, 301):
            assert wait_until(lambda: lane._ready("test", "v640") or held.wrong, 10,
                              step=0.002), f"frame {i - 1} was never written to the socket"
            held.check_holds()
            delay = last + 1 / 30 - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            last = time.monotonic()
            assert lane.publish_media("test", "v640", _frame(i),
                                      capture_ms=int(time.time() * 1000)) is True, \
                f"frame {i} was not sent although the one before it was written: {lane.counters()}"
        held.check()                                   # and it saw paho write the frames
        c_lane = lane.counters()
        published = lane.published_count("test", "v640")
        out, _ = child.communicate(f"{published}\n", timeout=60)
        res = json.loads(out.strip().splitlines()[-1])
    finally:
        if child.poll() is None:
            child.kill()
        lane.stop()
    seqs, c = res["sequences"], res["counters"]
    assert published == 300 and c_lane["shed"] == 0 and c_lane["send_failed"] == 0, c_lane
    assert seqs and all(b > a for a, b in zip(seqs, seqs[1:])), "sequence did not strictly rise"
    assert res["mismatched"] == 0
    assert c["received"] == (c["delivered"] + c["superseded"] + c["dropped_oversize"]
                             + c["dropped_malformed"] + c["dropped_out_of_order"]
                             + res["waiting"])
    assert c["received"] == published, (c, published)   # every frame the lane sent arrived
    assert c["delivered"] == len(seqs)
    # each arrived once and was moved on: none dropped as out of order, oversize or malformed
    assert c["dropped_out_of_order"] == c["dropped_oversize"] == c["dropped_malformed"] == 0, c
    assert c["delivered"] + c["superseded"] == c["received"], c


def test_scen_media_frame_delivery_second_process_control_in_process():
    """The control of SCEN-MEDIA-FRAME-DELIVERY-SECOND-PROCESS: the same run in one process on
    the in-process lane gives the same sequence property."""
    from composebus.media import InProcessMediaLane
    lane = InProcessMediaLane(MEDIA_RATE)
    lane.start()
    seqs, bad = [], []
    sub = lane.subscribe_media("test", "v640", lambda f: (seqs.append(f.sequence),
                               bad.append(f.data != _frame(f.sequence))), max_frame_bytes=65536)
    start = time.monotonic()
    for i in range(1, 301):
        delay = start + (i - 1) / 30 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        lane.publish_media("test", "v640", _frame(i), capture_ms=1)
    assert sub.wait_idle(5)
    c = sub.counters()
    assert seqs and all(b > a for a, b in zip(seqs, seqs[1:]))
    assert not any(bad)
    assert c["received"] == 300 == c["delivered"] + c["superseded"]
    sub.close()
    lane.stop()


# --------------------------------------------------------------------------- #
# REQ-MEDIA-CONTROL-LANE-LATENCY
# --------------------------------------------------------------------------- #

def _round_trips(a, b, ns, n=200, gap_s=0.015):
    seen = {}
    ev = threading.Event()

    def cb(name, value, old):
        seen[value] = time.perf_counter()
        ev.set()

    b.bus.subscribe(ns, cb)
    time.sleep(0.3)
    rtts = []
    base = int(time.time() * 1000) * 1000
    for i in range(n):
        v = base + i
        ev.clear()
        t0 = time.perf_counter()
        a.bus.publish_state(ns, v)
        ev.wait(2.0)
        if v in seen:
            rtts.append((seen[v] - t0) * 1000)
        time.sleep(gap_s)
    return rtts


def _p95(xs):
    return statistics.quantiles(xs, n=20)[18]


def _stream_at_30(stop, send):
    """``send()`` 30 times a second until ``stop`` is set."""
    start, i = time.monotonic(), 0
    while not stop.is_set():
        i += 1
        send()
        delay = start + i / 30 - time.monotonic()
        if delay > 0:
            stop.wait(delay)


@pytest.mark.skipif(not SLOW, reason="evidence for the home broker, not a check: a loaded "
                                     "machine can miss the bound; set COMPOSEIO_MEDIA_SLOW=1")
def test_scen_media_control_lane_latency_with_stream(media_broker):
    """SCEN-MEDIA-CONTROL-LANE-LATENCY-WITH-STREAM. The bound (Q-MEDIA-CONTROL-LATENCY-BOUND): p95 at most max(2 x no-stream p95, no-stream p95 + 50 ms),
    read in the same run. If the third set (the same stream on the control client) is not
    over the bound the run is VOID and says so: a skip naming the numbers, never a pass."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    a = App(broker.port, "mltest-lat-a")
    b = App(broker.port, "mltest-lat-b")
    lane_a = MQTTMediaLane.for_transport(a.t, media_bytes_per_s=MEDIA_RATE)
    lane_b = MQTTMediaLane.for_transport(b.t, media_bytes_per_s=MEDIA_RATE)
    lane_a.start()
    lane_b.start()
    sub = lane_b.subscribe_media("test", "v640", lambda f: None, max_frame_bytes=65536)
    raw_seen = [0]
    b.t.subscribe_foreign("mltest-raw/ctl/v640", lambda t, p: raw_seen.__setitem__(
        0, raw_seen[0] + 1))
    frame = _frame(7)                              # 32768 bytes, 30 a second: 983040 B/s
    stop = threading.Event()
    try:
        lane_a.open("test")
        lane_b.open("test")
        assert wait_until(lambda: lane_a.is_connected("test") and lane_b.is_connected("test"), 10)
        quiet = _round_trips(a, b, "mltest/lat/rt0")
        th = threading.Thread(target=_stream_at_30, args=(stop, lambda: lane_a.publish_media(
            "test", "v640", frame, capture_ms=int(time.time() * 1000))), daemon=True)
        th.start()
        time.sleep(0.5)
        on_lane = _round_trips(a, b, "mltest/lat/rt1")
        stop.set()
        th.join(5)
        stop.clear()
        th = threading.Thread(target=_stream_at_30, args=(stop, lambda: a.t.send_foreign(
            "mltest-raw/ctl/v640", frame, qos=0)), daemon=True)
        th.start()
        time.sleep(0.5)
        on_control = _round_trips(a, b, "mltest/lat/rt2")
        stop.set()
        th.join(5)
    finally:
        stop.set()
        sub.close()
        lane_a.stop()
        lane_b.stop()
        a.stop()
        b.stop()
    for xs in (quiet, on_lane, on_control):
        assert len(xs) >= 195, len(xs)
    p0, p1, p2 = _p95(quiet), _p95(on_lane), _p95(on_control)
    bound = max(2 * p0, p0 + 50.0)
    print(f"control round trip p95 ms: no stream {p0:.2f}, stream on lane {p1:.2f}, "
          f"stream on control {p2:.2f}; bound {bound:.2f}; lane frames delivered "
          f"{sub.counters()['delivered']}, control-socket frames {raw_seen[0]}")
    assert sub.counters()["delivered"] > 0 and raw_seen[0] > 0, "a stream did not run"
    assert p1 <= bound, f"control p95 {p1:.2f} ms with the stream on the lane, bound {bound:.2f}"
    if p2 <= bound:
        pytest.skip(f"VOID, not passed: the control did not show a delay the bound forbids "
                    f"(no stream {p0:.2f} ms, on lane {p1:.2f} ms, on the control client "
                    f"{p2:.2f} ms, bound {bound:.2f} ms), so this run proves nothing")


# --------------------------------------------------------------------------- #
# The broker's packet limit, and the login a lane takes from its control transport
# --------------------------------------------------------------------------- #

def _connack(lc, max_packet):
    """Hand a lane connection a CONNACK (as paho would) that announces ``max_packet`` as the
    broker's Maximum Packet Size, or none when it is None."""
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    props = Properties(PacketTypes.CONNACK)
    if max_packet is not None:
        props.MaximumPacketSize = max_packet
    lc._on_connect(lc.client, None, {}, 0, props)


def _limit_lane(port, client_id, cap=None):
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    lane = MQTTMediaLane("127.0.0.1", port, media_bytes_per_s=1e9,
                         options=MQTTMediaLaneOptions(client_id=client_id, max_payload_bytes=cap))
    lane.start()
    lane.open("test")
    assert wait_until(lambda: lane.is_connected("test"), 10)
    return lane, lane._clients[("test", "pub")]


def test_the_lane_refuses_a_frame_over_the_brokers_announced_packet_size(media_broker):
    """A CONNACK that announces a Maximum Packet Size of 500,000 caps the lane's frames: a
    600,000-byte frame is refused at publish with ValueError and never reaches the broker; a
    400,000-byte one is sent. The lane's own cap (4,000,000 here) is the larger, so the
    broker's limit is what refuses. The control: the same lane before that CONNACK sends a
    600,000-byte frame."""
    broker = media_broker()
    watcher = RawWatcher(broker.port, "_media/#", client_id="mltest-mps-w")
    lane, lc = _limit_lane(broker.port, "mltest-mps", cap=4_000_000)
    try:
        assert lane.publish_media("test", "v", b"c" * 600_000, capture_ms=1) is True
        assert wait_until(lambda: len(watcher.snapshot()) == 1, 10)     # on the wire: ready
        _connack(lc, 500_000)
        assert lane.counters()["lanes"]["test"]["max_packet_size"] == 500_000
        with pytest.raises(ValueError, match="Maximum Packet Size 500000"):
            lane.publish_media("test", "v", b"x" * 600_000, capture_ms=1)
        assert lane.publish_media("test", "v", b"y" * 400_000, capture_ms=1) is True
        assert wait_until(lambda: len(watcher.snapshot()) == 2, 10)
        assert [len(m[1]) for m in watcher.snapshot()] == [600_028, 400_028]
        assert lane.counters()["lanes"]["test"]["connected"] is True
    finally:
        lane.stop()
        watcher.close()


def test_a_held_frame_over_a_later_connack_limit_is_not_sent(media_broker):
    """A frame accepted at publish and held under the budget is not sent once a CONNACK has
    announced a smaller Maximum Packet Size: the lane's timer drops it, counted
    ``send_failed`` and ``over_broker_limit``, so it never reaches the broker. The control: the
    first frame, sent before that CONNACK, did reach it."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    watcher = RawWatcher(broker.port, "_media/#", client_id="mltest-mph-w")
    lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=700_000,
                         options=MQTTMediaLaneOptions(client_id="mltest-mph")).start()
    try:
        lane.open("test")
        assert wait_until(lambda: lane.is_connected("test"), 10)
        assert lane.publish_media("test", "v", b"a" * 600_000, capture_ms=1) is True
        assert lane.publish_media("test", "v", b"b" * 600_000, capture_ms=1) is False   # held
        _connack(lane._clients[("test", "pub")], 500_000)
        time.sleep(2.0)                             # the budget window has passed twice
        c = lane.counters()
        assert (c["published"], c["send_failed"], c["shed"]) == (1, 1, 0), c
        assert c["lanes"]["test"]["over_broker_limit"] == 1
        assert [len(m[1]) for m in watcher.snapshot()] == [600_028]
        assert c["lanes"]["test"]["connected"] is True
    finally:
        lane.stop()
        watcher.close()


def test_with_no_limit_announced_the_lane_caps_a_frame_at_1_mib(media_broker):
    """With no Maximum Packet Size in the CONNACK the lane's cap is its default, 1,048,576
    bytes of payload (the header and the codec bytes), not MQTT's protocol maximum: a
    1,100,000-byte frame is refused and a 1,000,000-byte one is sent. A cap set in options wins
    when it is the smaller: 300,000 refuses a 400,000-byte frame although the broker's
    announced limit (2,000,000) would take it."""
    broker = media_broker()
    lane, lc = _limit_lane(broker.port, "mltest-mpd")
    small, small_lc = _limit_lane(broker.port, "mltest-mpo", cap=300_000)
    try:
        _connack(lc, None)
        assert lane.link.max_payload_bytes == 1_048_576
        assert lane.counters()["lanes"]["test"]["max_packet_size"] is None
        with pytest.raises(ValueError, match="max_payload_bytes 1048576"):
            lane.publish_media("test", "v", b"x" * 1_100_000, capture_ms=1)
        assert lane.publish_media("test", "v", b"y" * 1_000_000, capture_ms=1) is True
        _connack(small_lc, 2_000_000)
        with pytest.raises(ValueError, match="max_payload_bytes 300000"):
            small.publish_media("test", "v", b"x" * 400_000, capture_ms=1)
        assert small.publish_media("test", "v", b"y" * 200_000, capture_ms=1) is True
    finally:
        lane.stop()
        small.stop()


def test_a_frame_over_a_real_brokers_packet_limit_is_refused_and_the_connection_stays(media_broker):
    """On a mosquitto with ``max_packet_size 1000000`` (which it announces in its CONNACK), a
    1.2 MB frame is refused at publish with ValueError and the lane's connection stays up; a
    900 kB frame is delivered. The control, the instrument's own: a raw client that sends the
    same 1.2 MB frame is dropped by the broker ("oversize packet"), which is what the lane
    would suffer if it sent it."""
    import paho.mqtt.client as mqtt
    from composeio.paho_compat import new_paho_client
    broker = media_broker("max_packet_size 1000000\n")
    watcher = RawWatcher(broker.port, "_media/#", client_id="mltest-mpr-w")
    raw, dropped = new_paho_client(mqtt=mqtt, client_id="mltest-mpr-raw", protocol=mqtt.MQTTv5), []
    raw.on_disconnect = lambda *a, **k: dropped.append(True)
    raw.connect("127.0.0.1", broker.port)
    raw.loop_start()
    lane, lc = _limit_lane(broker.port, "mltest-mpr", cap=4_000_000)
    try:
        raw.publish("_media/test/raw", b"r" * 1_200_000, qos=0)
        assert wait_until(lambda: dropped, 5), "the broker took a packet over its limit"
        assert lane.counters()["lanes"]["test"]["max_packet_size"] == 1_000_000
        with pytest.raises(ValueError, match="Maximum Packet Size 1000000"):
            lane.publish_media("test", "v", b"x" * 1_200_000, capture_ms=1)
        assert lane.publish_media("test", "v", b"y" * 900_000, capture_ms=1) is True
        assert wait_until(lambda: [len(m[1]) for m in watcher.snapshot()] == [900_028], 10)
        time.sleep(1.0)
        row = lane.counters()["lanes"]["test"]
        assert (row["connected"], row["connects"], row["disconnects"]) == (True, 1, 0), row
        assert f"{lc.client_id}" not in "".join(
            line for line in broker.log_text().splitlines() if "oversize" in line)
    finally:
        raw.loop_stop()
        lane.stop()
        watcher.close()


def test_for_transport_refuses_a_login_or_client_id_in_options_even_the_default():
    """``for_transport`` takes the client id, the user and the password from the control
    transport. An options value that sets any of them is a TypeError naming it, even when it
    is set to the value a lane would use by default ("composeio", or an empty login). The
    control: options with none of them is taken, and the lane has the transport's id and
    login; a lane built with no options has the default id."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    from composeio.transport_mqtt import MQTTTransport
    t = MQTTTransport(broker="127.0.0.1", port=9, client_id="mltest-ft", username="u",
                      password="p")
    for field, value in (("client_id", "composeio"), ("client_id", "mltest-ft"),
                         ("username", ""), ("username", "u"), ("password", "")):
        with pytest.raises(TypeError, match=field):
            MQTTMediaLane.for_transport(t, media_bytes_per_s=1.0,
                                        options=MQTTMediaLaneOptions(**{field: value}))
    lane = MQTTMediaLane.for_transport(t, media_bytes_per_s=1.0,
                                       options=MQTTMediaLaneOptions(beyond_home=False))
    assert (lane.client_id, lane.username, lane.password) == ("mltest-ft", "u", "p")
    assert MQTTMediaLane(media_bytes_per_s=1.0).client_id == "composeio"
    assert MQTTMediaLaneOptions().client_id is None


# --------------------------------------------------------------------------- #
# The optional layer: a bus that never opens a lane is unchanged
# --------------------------------------------------------------------------- #

def test_importing_composeio_opens_no_lane():
    """REQ-MEDIA-OPTIONAL-LAYER: importing composeio (and its bus, its app and its
    MQTT transport) imports no lane module, starts no lane thread and builds no lane. The control:
    importing the lane module and opening a lane does show up in the same probe."""
    probe = ("import sys, threading, gc\n"
             "import composeio, composeio.bus, composeio.transport_mqtt, composeio.app\n"
             "mods = sorted(m for m in sys.modules if 'media' in m)\n"
             "threads = sorted(t.name for t in threading.enumerate() if 'media' in t.name"
             " or t.name.startswith('mqtt-loop'))\n"
             "print(mods, threads)\n")
    env = dict(os.environ)
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                         env=env, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[] []", out.stdout
    control = probe + ("from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions\n"
                       "l = MQTTMediaLane('127.0.0.1', 9, media_bytes_per_s=1e6, "
                       "options=MQTTMediaLaneOptions(client_id='probe')); l.start(); "
                       "l.open('test')\n"
                       "print(sorted(m for m in sys.modules if 'media' in m))\n"
                       "print(sorted(t.name for t in threading.enumerate() "
                       "if t.name.startswith('mqtt-loop')))\n"
                       "l.stop()\n")
    out2 = subprocess.run([sys.executable, "-c", control], capture_output=True, text=True,
                          env=env, timeout=120)
    assert out2.returncode == 0, out2.stderr
    lines = out2.stdout.strip().splitlines()
    assert "composeio.media_lane_mqtt" in lines[1] and "composebus.media" in lines[1]
    assert "mqtt-loop" in lines[2]


def test_a_bus_without_a_lane_subscribes_to_no_media_topic(media_broker):
    """REQ-MEDIA-OPTIONAL-LAYER on the broker: an app that never opens a lane makes one connection and no
    `_media/` subscription or publish (the broker's log). The control: the same app with a lane
    makes a second client that does subscribe `_media/`."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    app = App(broker.port, "mltest-plain")
    try:
        app.bus.subscribe("mltest/plain/x", lambda *a: None)
        app.bus.subscribe_pattern("mltest/plain/*", lambda *a: None)
        app.bus.publish_state("mltest/plain/y", 1)
        time.sleep(0.5)
        assert [c for c in broker.clients() if c.startswith("mltest-plain")] == ["mltest-plain"]
        subs = broker.subscriptions("mltest-plain")
        assert subs and not any("_media" in s for s in subs)
        assert not any("_media" in p[2] for p in broker.publishes("mltest-plain"))
        lane = MQTTMediaLane.for_transport(app.t, media_bytes_per_s=MEDIA_RATE)
        lane.start()
        s = lane.subscribe_media("test", "v640", lambda f: None, max_frame_bytes=64)
        sub_id = lane.counters()["lanes"]["test"]["clients"]["sub"]
        assert wait_until(lambda: broker.subscriptions(sub_id) == ["_media/test/v640"], 10)
        assert not any("_media" in s for s in broker.subscriptions("mltest-plain"))
        s.close()
        lane.stop()
    finally:
        app.stop()


def test_the_mqtt_lane_takes_its_rate_from_configuration():
    """The MQTT lane's media_bytes_per_s has no default (leaving it out is a ValueError
    naming it), None is refused at start naming the field, and the lane's link carries the
    configured value. The control: a configured rate starts. No broker is needed: start() does
    not connect."""
    from composebus.media import MediaRouteRefused
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    with pytest.raises(ValueError, match="media_bytes_per_s"):
        MQTTMediaLane("127.0.0.1", 9, options=MQTTMediaLaneOptions(client_id="mltest-rate"))
    unknown = MQTTMediaLane("127.0.0.1", 9, media_bytes_per_s=None,
                            options=MQTTMediaLaneOptions(client_id="mltest-rate"))
    with pytest.raises(MediaRouteRefused, match="media_bytes_per_s"):
        unknown.start()
    assert unknown.started is False
    lane = MQTTMediaLane("127.0.0.1", 9, media_bytes_per_s=125000.0,
                         options=MQTTMediaLaneOptions(client_id="mltest-rate"))
    assert lane.link.media_bytes_per_s == 125000.0
    assert (lane.link.carried_kinds, lane.link.lossy, lane.link.retains_state,
            lane.link.clock_shared) == (frozenset({"media"}), True, False, None)
    lane.start()
    assert lane.started is True
    lane.stop()
    marked = MQTTMediaLane("127.0.0.1", 9, media_bytes_per_s=1.0,
                           options=MQTTMediaLaneOptions(client_id="mltest-rate", beyond_home=True))
    with pytest.raises(MediaRouteRefused, match="beyond the home network"):
        marked.start()


#: A main before the media lane: the tree with no media lane (the optional-layer baseline).
PRE_LANE_BASE = "a86dad7de3c8d5ea57a32064bda05ab062a54228"


@pytest.fixture(scope="module")
def pre_lane_tree(tmp_path_factory):
    """The pre-lane tree's three packages, extracted from git (never imported here: only run
    in a child process). Skips, saying the baseline was NOT run, when git or the commit is not
    in this clone."""
    import shutil
    import tarfile
    git = shutil.which("git")
    repo = HERE.parents[2]
    if git is None or subprocess.run([git, "-C", str(repo), "cat-file", "-e",
                                      PRE_LANE_BASE + "^{commit}"]).returncode != 0:
        pytest.skip(f"the pre-lane base {PRE_LANE_BASE[:7]} is not in this clone: the "
                    f"optional-layer baseline was NOT run")
    out = tmp_path_factory.mktemp("prelane")
    arc = subprocess.run([git, "-C", str(repo), "archive", PRE_LANE_BASE,
                          "python/composebus/composebus", "python/compose_plugins/compose_plugins",
                          "python/composeio"], capture_output=True, check=True).stdout
    import io
    with tarfile.open(fileobj=io.BytesIO(arc)) as tf:
        tf.extractall(out, filter="data")
    assert not (out / "python/composebus/composebus/media.py").exists()
    return out / "python"


def _run_plain_app(py_root, port, cid):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(py_root / "composebus"), str(py_root / "compose_plugins"), str(py_root)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    out = subprocess.run([sys.executable, str(HERE / "_plain_app.py"), str(port), cid],
                         capture_output=True, text=True, env=env, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


#: The media lane's modules (CMP-MEDIA-LANE-API, CMP-MEDIA-LANE-MQTT): a bus that opens no lane
#: imports none of them (REQ-MEDIA-OPTIONAL-LAYER).
MEDIA_LANE_MODULES = frozenset({"composebus.media", "composeio.media", "composeio.media_lane_mqtt"})
#: The relay app (CMP-MEDIA-RELAY-APP) is a script, not a package module, so it is judged by its file.
MEDIA_RELAY_FILE = "compose_projects/media_relay/relay.py"


def test_a_device_that_never_opens_a_lane_behaves_as_on_the_pre_lane_tree(media_broker,
                                                                          pre_lane_tree):
    """REQ-MEDIA-OPTIONAL-LAYER: the same plain app (it never opens a lane) is run on this tree
    and on the pre-lane tree (a86dad7) against one broker. On this tree it imports none of the
    media lane's modules (composebus.media, composeio.media, composeio.media_lane_mqtt) nor the
    relay app's file, and starts no media thread; it makes the same subscriptions and the same
    publishes (QoS, retain, topic) as on the pre-lane tree, as the broker's log tells them, none
    under `_media/`, with one client each. The rest of its module list is not compared with the
    pre-lane tree's: modules main added since a86dad7 are not the lane's. The probe is not blind:
    it must list the bus, the transport and the app modules it imported, and the control
    (test_a_bus_without_a_lane_subscribes_to_no_media_topic) shows a lane adds a client and a
    `_media/` subscription."""
    broker = media_broker()
    head_root = HERE.parents[1]
    base = _run_plain_app(pre_lane_tree, broker.port, "mltest-base")
    head = _run_plain_app(head_root, broker.port, "mltest-head")
    for run in (base, head):
        assert {"composebus.bus", "composeio.bus", "composeio.transport_mqtt",
                "composeio.app"} <= set(run["all_modules"]), run["all_modules"]
        assert any(f.endswith("composeio/transport_mqtt.py")
                   for f in (Path(f).as_posix() for f in run["files"])), run["files"]
    assert sorted(MEDIA_LANE_MODULES & set(head["all_modules"])) == []
    assert [f for f in head["files"] if Path(f).as_posix().endswith(MEDIA_RELAY_FILE)] == []
    assert not any("media" in m for m in head["modules"])
    assert not any("media" in th for th in head["threads"]), head["threads"]
    subs = {cid: broker.subscriptions(cid) for cid in ("mltest-base", "mltest-head")}
    pubs = {cid: [(q, r, t) for q, r, t, _ in broker.publishes(cid)]
            for cid in ("mltest-base", "mltest-head")}
    assert subs["mltest-base"] and subs["mltest-head"] == subs["mltest-base"]
    assert pubs["mltest-base"] and pubs["mltest-head"] == pubs["mltest-base"]
    assert not any("_media" in s for s in subs["mltest-head"])
    assert not any("_media" in t for _, _, t in pubs["mltest-head"])
    assert [c for c in broker.clients() if c.startswith("mltest-")] == ["mltest-base",
                                                                         "mltest-head"]


# ------------------------------------------------- packet size to the byte; QoS 0 ---------- #

@pytest.mark.parametrize("payload, total", [
    # one byte of fixed header, the remaining length, 2 + 5 topic, 1 property length, payload
    (0, 10), (119, 129), (120, 131), (16_375, 16_386), (16_376, 16_388),
])
def test_publish_packet_size_counts_every_byte(payload, total):
    from composeio.media_lane_mqtt import publish_packet_size
    assert publish_packet_size("a/b/c", payload) == total


def test_a_frame_at_the_brokers_limit_is_taken_and_one_byte_over_is_refused(media_broker):
    broker = media_broker()
    lane, lc = _limit_lane(broker.port, "mltest-exact")
    try:
        # 1 + 2 (remaining length) + 2 + len("_media/test/v") + 1 + 28 header + data
        exact = 1000 - 1 - 2 - 2 - len("_media/test/v") - 1 - 28
        _connack(lc, 1000)
        with pytest.raises(ValueError, match="1001 bytes"):
            lane.publish_media("test", "v", b"x" * (exact + 1), capture_ms=1)
        assert lane.publish_media("test", "v", b"x" * exact, capture_ms=1) is True
    finally:
        lane.stop()


def test_the_lane_subscribes_its_frame_topics_at_qos_0(media_broker):
    """IF-MEDIA-NAMESPACES. Both ways a subscription is made: at the CONNACK (the first, made
    before the connection is up) and at once on a connection already up (the second)."""
    broker = media_broker()
    lane, _lc = _limit_lane(broker.port, "mltest-qos")
    try:
        lane.subscribe_media("test", "first", lambda f: None, max_frame_bytes=100)
        assert wait_until(lambda: lane.is_connected("test"), 10)
        lane.subscribe_media("test", "second", lambda f: None, max_frame_bytes=100)
        cid = lane.counters()["lanes"]["test"]["clients"]["sub"]

        def asked():
            return dict((topic, int(qos)) for qos, topic in re.findall(
                rf"^\d+: {re.escape(cid)} (\d+) (\S+)$", broker.log_text(), re.M))
        assert wait_until(lambda: len(asked()) == 2, 10), asked()
        assert asked() == {"_media/test/first": 0, "_media/test/second": 0}
    finally:
        lane.stop()
