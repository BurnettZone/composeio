"""Spec 108, the MQTT lane, the relay and the description reader:

* A link drop never leaves a variant waiting: the forced interleaving (a disconnect between
  paho's ``publish()`` and the lane's record of it), a frame waiting on the socket when the link
  drops, and a stress loop of 600 cuts (with COMPOSEIO_MEDIA_SLOW=1).
* At most one frame in flight per VARIANT, not per lane.
* Each relay's health record is its own; a relay refused at start replaces none.
* A refused description is logged once per (field, rule), in a line of at most 500 characters.
* ``relay.stop()`` ends the relay's health publishing.
* A publish racing ``stop()`` is refused and opens no connection; ``stop()`` returns within 2 s,
  also with a stalled link.

Real-broker rows use the throwaway mosquitto of ``media_broker`` (127.0.0.1, a free port).
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import socket
import threading
import time

import pytest

from composebus.media import HEADER_LENGTH
from composeio.media_lane_mqtt import publish_packet_size

from .conftest import (GOLDEN, MEDIA_RATE, App, HeldWhileWritten, RawWatcher, load_relay,
                       pin_send_buffer, wait_until)
from .blackbox.mjpeg import Src

SLOW = os.environ.get("COMPOSEIO_MEDIA_SLOW") == "1"
#: A frame the stalled path cannot take whole, so it is still waiting in paho. Under the local
#: mosquitto's packet limit (2.1.2 drops a client at 2,000,000 bytes: "oversize packet"). The
#: path is kept from absorbing it by the proxy's small receive buffer (macOS loopback buffers
#: absorbed all 1.9 MB once without it) and by the publishing socket's send buffer, pinned by
#: ``pin_send_buffer`` before each stall (Linux autotunes it to MBs and took all 1.9 MB). Each
#: test asserts the frame is waiting before it goes on.
BIG = 1_900_000
#: The lane's own cap in these tests, above BIG (its default, 1,048,576, would refuse BIG); the
#: broker's announced Maximum Packet Size, 2,000,000 on this mosquitto, still takes BIG.
BIG_CAP = 4_000_000


class Proxy:
    """A TCP proxy to the broker whose client-to-broker direction can be STALLED (it stops
    taking bytes, as a link that has stopped moving) and whose connections can be CUT (both
    sockets shut, as a link that drops). Adapted from the independent test set's proxy."""

    def __init__(self, to_port: int):
        self.to = to_port
        self.stalled = threading.Event()
        self.socks, self.dead = [], False
        self.ls = socket.socket()
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)   # inherited on accept
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(20)
        self.port = self.ls.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.dead:
            try:
                a, _ = self.ls.accept()
            except OSError:
                return
            b = socket.create_connection(("127.0.0.1", self.to))
            self.socks += [a, b]
            threading.Thread(target=self._pipe, args=(a, b, True), daemon=True).start()
            threading.Thread(target=self._pipe, args=(b, a, False), daemon=True).start()

    def _pipe(self, s, d, up):
        try:
            while not self.dead:
                while up and self.stalled.is_set() and not self.dead:
                    time.sleep(0.01)
                data = s.recv(65536)
                if not data:
                    break
                d.sendall(data)
        except OSError:
            pass
        for x in (s, d):
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cut(self):
        socks, self.socks = self.socks, []
        for x in socks:
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.dead = True
        self.stalled.clear()
        self.cut()
        self.ls.close()


def _lane(port, client_id, budget=1e9):
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    return MQTTMediaLane("127.0.0.1", port, media_bytes_per_s=budget,
                         options=MQTTMediaLaneOptions(client_id=client_id, reconnect_min_delay_s=0.1,
                                                      reconnect_max_delay_s=0.5,
                                                      max_payload_bytes=BIG_CAP))


def _pub_client(lane):
    return lane._clients[("camera", "pub")]


def _reconnected(lc, before: int, timeout: float = 10.0) -> bool:
    return wait_until(lambda: lc.snapshot()["connects"] > before and lc.snapshot()["connected"],
                      timeout, 0.005)


def _flows(pub, watcher, n=60, payload=b"c" * 100) -> int:
    """Offer ``n`` small frames, each once the lane says the one before it is written (waited
    for up to 10 s: a variant held 'not ready' for ever fails here) and at least 50 ms after
    it; each must be sent at once, and the lane may hold none back on any ground but an
    unwritten frame (``HeldWhileWritten``). Then wait for every one to arrive at ``watcher``, a
    raw MQTT client outside the library (a lane subscriber's newest-wins slot may supersede a
    frame, as specified, so it is not the count of what the network carried), so a slow
    network is waited for, not counted short. How many of ``payload`` arrived.

    What is judged is what the lane controls: whether the variant becomes ready again and
    sends. A count of arrivals in a fixed time judged the machine (39 of 60 arrived on a
    machine whose network loop writes 50 ms late, with 3 shed)."""
    start = len(watcher.snapshot())
    held = HeldWhileWritten(pub)
    try:
        for i in range(n):
            assert wait_until(lambda: pub._ready("camera", "v") or held.wrong, 10, 0.002), \
                f"the variant is stuck: frame {i} of {n} never became ready, {pub.counters()}"
            held.check_holds()
            assert pub.publish_media("camera", "v", payload, capture_ms=1) is True, \
                f"frame {i} of {n} was not sent although the variant was ready, {pub.counters()}"
            time.sleep(0.05)
        held.check()                                    # and it saw paho write the frames
    finally:
        held.close()

    def arrived():
        return sum(m[1][HEADER_LENGTH:] == payload for m in watcher.snapshot()[start:])
    wait_until(lambda: arrived() >= n, 10)
    print("MEDIA-1 flows: sent", n, "arrived", arrived(), pub.counters())
    return arrived()


# ------------------------------------------------- a link drop and a waiting variant -- #

@pytest.mark.parametrize("cut", [False, True], ids=["control_no_cut", "cut_in_the_window"])
def test_a_disconnect_between_hand_off_and_record_leaves_no_variant_waiting(
        media_broker, cut):
    """The forced interleaving. A hook between paho's ``publish()`` (once the send has let the
    connection's ``handoff`` lock go) and the lane's record of it drops the link while paho holds
    the packet and waits until the disconnect callback has run
    and the lane has reconnected; only then does ``send()`` go on to its record. paho discards
    the packet on reconnect, so a record made now would hold the variant 'not ready' for ever:
    the lane says connected, ``shed`` climbs and nothing of the variant is sent. The control
    runs the same hook with no cut."""
    broker = media_broker()
    px = Proxy(broker.port)
    pub = _lane(px.port, "mltest-f21p").start()
    w = RawWatcher(broker.port, "_media/camera/#", client_id="mltest-f21w")
    try:
        pub.open("camera")
        assert wait_until(lambda: pub.is_connected("camera"))
        time.sleep(0.5)
        lc = _pub_client(pub)
        assert _flows(pub, w, 5, b"a" * 100) == 5, pub.counters()   # the link carries frames
        pin_send_buffer(lc)
        px.stalled.set()                                # the uplink stops taking bytes
        pub.publish_media("camera", "v", b"z" * BIG, capture_ms=1)
        time.sleep(0.5)
        assert pub._ready("camera", "v") is False, "precondition: the big frame is not waiting"
        with lc.lock:
            lc.unsent.clear()                           # only so the next frame reaches send()
        handoff, sender = lc.handoff, threading.current_thread()
        hooked = []

        class ThenTheLinkDrops:
            """The ``handoff`` lock; the sender's release of it runs the cut once."""

            def __enter__(self):
                return handoff.__enter__()

            def __exit__(self, *exc):
                handoff.__exit__(*exc)                  # paho has queued the packet
                if threading.current_thread() is not sender or hooked:
                    return
                hooked.append(True)
                before = lc.snapshot()["connects"]
                if cut:
                    px.cut()                            # the link drops ...
                px.stalled.clear()
                if cut:                                 # ... and returns before send() records
                    assert _reconnected(lc, before), "the lane never reconnected"

        lc.handoff = ThenTheLinkDrops()
        pub.publish_media("camera", "v", b"b" * 100, capture_ms=1)
        assert hooked, "the hook never ran: the frame did not reach send()"
        assert wait_until(lambda: pub.is_connected("camera"), 10)
        time.sleep(1.0)
        delivered = _flows(pub, w)
        c = pub.counters()
        print("MEDIA-1", "cut" if cut else "control", "delivered", delivered, "of 60",
              {k: c[k] for k in ("published", "shed", "send_failed")},
              "ready", pub._ready("camera", "v"))
        assert delivered == 60, f"{delivered} of 60 sent frames arrived after the link drop, {c}"
    finally:
        pub.stop()
        w.close()
        px.close()


def test_a_link_drop_forgets_the_frame_waiting_on_the_socket(media_broker):
    """No injection. A frame waits on a stalled socket (handed to paho, not yet written); the
    link drops and returns. paho discards that frame on reconnect, so the lane must forget it:
    a lane that kept its record of it would report the variant not ready for ever."""
    broker = media_broker()
    px = Proxy(broker.port)
    pub = _lane(px.port, "mltest-f21k-p").start()
    w = RawWatcher(broker.port, "_media/camera/#", client_id="mltest-f21k-w")
    try:
        pub.open("camera")
        assert wait_until(lambda: pub.is_connected("camera"))
        time.sleep(0.3)
        lc = _pub_client(pub)
        pin_send_buffer(lc)
        px.stalled.set()
        pub.publish_media("camera", "v", b"z" * BIG, capture_ms=1)
        time.sleep(0.5)
        assert pub._ready("camera", "v") is False, "the stalled frame was not waiting"
        before = lc.snapshot()["connects"]
        px.cut()
        px.stalled.clear()
        assert _reconnected(lc, before)
        time.sleep(0.3)
        delivered = _flows(pub, w, 40)
        print("MEDIA-1k delivered", delivered, "of 40", pub.counters())
        assert delivered == 40, f"{delivered} of 40 sent frames arrived after the link drop"
    finally:
        pub.stop()
        w.close()
        px.close()


@pytest.mark.skipif(not SLOW, reason="600 link cuts, about two minutes: set "
                                     "COMPOSEIO_MEDIA_SLOW=1")
def test_stress_600_link_cuts_never_leave_a_variant_waiting(media_broker):
    """The independent test set's natural-race loop, kept as a slow stress test: four variants
    fed in a tight loop while the link is cut 600 times at random moments; after each
    reconnect every variant must be ready again within 1.5 s."""
    broker = media_broker()
    px = Proxy(broker.port)
    pub = _lane(px.port, "mltest-f21stress").start()
    names = ["a", "b", "c", "d"]
    stop = threading.Event()
    try:
        pub.open("camera")
        assert wait_until(lambda: pub.is_connected("camera"))
        lc = _pub_client(pub)

        def feed():
            while not stop.is_set():
                for v in names:
                    pub.publish_media("camera", v, b"x" * 2000, capture_ms=1)
                time.sleep(0.0002)
        t = threading.Thread(target=feed, daemon=True)
        t.start()
        rng = random.Random(1)
        cuts, stuck, t0 = 0, None, time.monotonic()
        while cuts < 600 and stuck is None and time.monotonic() - t0 < 600:
            time.sleep(rng.random() * 0.05)
            n = lc.snapshot()["connects"]
            px.cut()
            cuts += 1
            assert _reconnected(lc, n, 15), f"no reconnect after cut {cuts}"
            time.sleep(0.05)
            bad = [v for v in names if not pub._ready("camera", v)]
            if bad and not wait_until(lambda: all(pub._ready("camera", v) for v in bad),
                                      1.5, 0.001):
                stuck = (cuts, [v for v in bad if not pub._ready("camera", v)])
        stop.set()
        t.join(5)
        print("MEDIA-1 stress cuts", cuts, "stuck", stuck, "seconds",
              round(time.monotonic() - t0), pub.counters())
        assert stuck is None, f"a variant stuck after cut {stuck[0]}: {stuck[1]}"
        assert cuts == 600
    finally:
        stop.set()
        pub.stop()
        px.close()


# ------------------------------------------------- one in flight per variant -------------- #

def test_one_frame_in_flight_per_variant_not_per_lane(media_broker):
    """Variant ``a`` has a frame waiting on a stalled socket and a newer one held; a frame of
    variant ``b`` on the same lane connection must still be handed to the network at once."""
    broker = media_broker()
    px = Proxy(broker.port)
    pub = _lane(px.port, "mltest-f2pv").start()
    try:
        pub.open("camera")
        assert wait_until(lambda: pub.is_connected("camera"))
        time.sleep(0.3)
        pin_send_buffer(_pub_client(pub))
        px.stalled.set()
        assert pub.publish_media("camera", "a", b"x" * BIG, capture_ms=1) is True
        time.sleep(0.3)
        assert pub._ready("camera", "a") is False, "precondition: a's frame is not waiting"
        assert pub.publish_media("camera", "a", b"x" * 100, capture_ms=1) is False  # a waits
        handed = pub.publish_media("camera", "b", b"y" * 100, capture_ms=1)
        print("MEDIA-pv a ready", pub._ready("camera", "a"), "b handed", handed)
        assert handed is True, "variant b waited for variant a's frame on the socket"
    finally:
        px.stalled.clear()
        pub.stop()
        px.close()


# ------------------------------------------------- each relay's own health ----------- #

def _relay(app, lane, ns, variant, src):
    relay_mod = load_relay()
    return relay_mod.MediaRelay(app.bus, lane, relay_mod.MediaRelayTarget(ns, "camera", variant),
                                relay_mod.mjpeg_source(src.url, 640, 480, 20, 65536))


def _health_records(port) -> dict:
    """topic -> value of every retained media health record on the broker, read by a new
    raw client (so only what is retained NOW is seen)."""
    w = RawWatcher(port, "#", client_id=f"mltest-health-read-{random.randrange(10 ** 6)}")
    try:
        time.sleep(1.0)
        out = {}
        for topic, payload, _qos, retain, _t in w.snapshot():
            if "/health/media" in topic and retain:
                v = json.loads(payload)
                out[topic] = v.get("val", v)
        return out
    finally:
        w.close()


def test_three_relays_each_health_record_is_its_own_and_a_refused_one_replaces_none(
        media_broker):
    """Two relays run in one app on one lane (variants r1 and r2); a third, on the lane and
    variant of the first, is refused at start (budget 0). Every running relay's record must
    still hold that relay, and only it, with no refusal in it; the refusal is in a record of
    its own. Before this fix all three wrote ``<app>/health/media``, so the last writer won."""
    from composebus.media import MediaRouteRefused
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    src = Src(fps=20)
    app = App(broker.port, "mltest-relays")
    lanes = [MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=b,
                           options=MQTTMediaLaneOptions(client_id="mltest-relays")) for b in (5e6, 5e6, 0)]
    r1 = _relay(app, lanes[0], "mltest/one/stream", "r1", src)
    r2 = _relay(app, lanes[1], "mltest/two/stream", "r2", src)
    r3 = _relay(app, lanes[2], "mltest/three/stream", "r1", src)
    try:
        r1.start()
        r2.start()
        assert wait_until(lambda: len([v for v in _health_records(broker.port).values()
                                       if v.get("relays")]) >= 2, 15), \
            _health_records(broker.port)
        with pytest.raises(MediaRouteRefused):
            r3.start()
        records = _health_records(broker.port)
        print("MEDIA-2 records", {t: (sorted(v.get("relays", {})), v.get("refused"))
                                 for t, v in records.items()})
        records = {t[len("composeio/global/"):] if t.startswith("composeio/global/") else t: v
                   for t, v in records.items()}
        running = {t: v for t, v in records.items() if not v.get("refused")}
        refused = {t: v for t, v in records.items() if v.get("refused")}
        assert sorted(sorted(v["relays"]) for v in running.values()) == [
            ["mltest/one/stream"], ["mltest/two/stream"]], "a running relay's record was replaced"
        assert set(running) == {"mltest-relays/health/media/camera/r1",
                                "mltest-relays/health/media/camera/r2"}
        assert len(refused) == 1, refused
        (rt, rv), = refused.items()
        assert rt not in running and "mltest/three/stream" in rv["refused"][0]["route"]
        assert "media_bytes_per_s 0" in rv["refused"][0]["reason"]
        assert "mltest/three/stream" not in rv.get("relays", {}) or not rv["relays"]
    finally:
        r1.stop()
        r2.stop()
        for lane in lanes:
            lane.stop()
        app.stop()
        src.s.close()


# ------------------------------------------------- the reader's log --------------------- #

def test_a_changing_bad_value_is_logged_once_and_a_line_is_capped(caplog):
    """A producer whose ``updated_at`` is a different non-number on each publish has ONE fault
    (updated_at, finite-number): one log line, however often it republishes. A different fault
    is logged. A 100 kB value that is not an object gives a line of at most 500 characters.
    Every refusal is counted."""
    from composebus.bus import ComposeIOBus
    from composebus.namespace import Scope
    from composeio.media import DescriptionReader
    bus = ComposeIOBus(bus_id="mltest-reader2")
    ns = "mltest/camera/feed/f2/stream"
    bus.register_namespace(ns, "json", scope=Scope.LOCAL)
    reader = DescriptionReader(bus, ns)
    g = json.loads((GOLDEN / "golden-description.json").read_text())

    def lines():                                        # (a capped line may lose "refused")
        return [r.getMessage() for r in caplog.records if r.name == "composeio.media"
                and r.getMessage().startswith("media description on ")]

    with caplog.at_level(logging.WARNING, logger="composeio.media"):
        for i in range(6):
            bus.publish_state(ns, dict(g, updated_at=f"not-a-number-{i}"))
        assert len(lines()) == 1, lines()
        assert "updated_at" in lines()[0] and ns in lines()[0]
        w = copy.deepcopy(g)
        w["variants"][0]["width"] = 0
        for i in range(3):                              # another fault: logged once
            bus.publish_state(ns, dict(w, updated_at=float(i)))
        assert len(lines()) == 2 and "variants[0].width" in lines()[1]
        bus.publish_state(ns, ["x" * 100_000])          # a huge value that is not an object
        assert len(lines()) == 3
        assert len(lines()[2]) <= 500, len(lines()[2])
        from composeio.media import MediaDescriptor, MediaDescriptorError
        with pytest.raises(MediaDescriptorError) as exc:  # the message itself quotes 80 at most
            MediaDescriptor.parse(["x" * 100_000])
        assert len(str(exc.value)) <= 200, len(str(exc.value))
        assert lines()[2].startswith(f"media description on {ns} refused: description")
        long_ns = "mltest/" + "n" * 480                 # the line's other part: the name
        bus.register_namespace(long_ns, "json", scope=Scope.LOCAL)
        long_reader = DescriptionReader(bus, long_ns)
        bus.publish_state(long_ns, dict(g, updated_at="x" * 200))
        assert len(lines()) == 4 and len(lines()[3]) <= 500, len(lines()[3])
        assert lines()[3].startswith(f"media description on {long_ns[:40]}")
        long_reader.close()
    assert reader.counters()["descriptions_refused"] == 10
    reader.close()


# ------------------------------------------------- relay.stop() ends its health ---------- #

def test_relay_stop_ends_its_health_publishing():
    """The relay's health is published every period while it runs (the control) and never
    after ``relay.stop()``."""
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane
    bus = ComposeIOBus(bus_id="mltest-rstop")
    bus.start(announce_time=False)
    src = Src(fps=20)
    relay_mod = load_relay()
    relay = relay_mod.MediaRelay(bus, InProcessMediaLane(MEDIA_RATE),
                                 relay_mod.MediaRelayTarget("mltest/rs/stream", "test", "v"),
                                 relay_mod.mjpeg_source(src.url, 640, 480, 20, 65536))
    start = relay.health.start
    relay.health.start = lambda period_s=None: start(0.1)          # a fast period for the test
    seen = []
    real = bus.publish_state

    def counting(name, *a, **k):
        if name == relay.health.namespace:
            seen.append(time.monotonic())
        return real(name, *a, **k)
    bus.publish_state = counting
    try:
        relay.start()
        assert wait_until(lambda: len(seen) >= 4, 5), f"health is not periodic: {len(seen)}"
        relay.stop()
        after = len(seen)
        time.sleep(0.8)                                 # eight periods
        print("MEDIA-rs publishes while running", after, "after stop", len(seen) - after)
        assert len(seen) == after, f"{len(seen) - after} health publishes after relay.stop()"
    finally:
        bus.publish_state = real
        if relay.started:
            relay.stop()
        relay.lane_transport.stop()
        bus.stop()
        src.s.close()


# ------------------------------------------------- publish racing stop() ------------- #

def test_a_publish_racing_stop_opens_no_connection_and_stop_is_quick(media_broker):
    """40 runs: a thread publishes in a tight loop while ``stop()`` is called at a random
    moment. After each stop no connection of the lane is left (the lane's own map, and the
    process's registry of running network loops) and the counters are whole; each stop
    returns within 2 s; a publish after stop raises RuntimeError and opens nothing. A network
    loop of the lane still running after stop is a connection left open too."""
    from composeio import paho_compat
    broker = media_broker()
    loop_name = f"mqtt-loop-127.0.0.1:{broker.port}"

    def loops_alive():
        return sum(1 for th in threading.enumerate() if th.name == loop_name and th.is_alive())
    rng = random.Random(6)
    leaks, broken, slow = [], [], []
    for n in range(40):
        loops_before = len(paho_compat._LOOPS)
        lane = _lane(broker.port, f"mltest-f26-{n}").start()
        lane.open("camera")
        offered, stop = [0], threading.Event()

        def feed():
            while not stop.is_set():
                try:
                    lane.publish_media("camera", "v", b"x" * 100, capture_ms=1)
                    offered[0] += 1
                except RuntimeError:
                    break
        t = threading.Thread(target=feed, daemon=True)
        t.start()
        time.sleep(0.02 + rng.random() * 0.03)
        t0 = time.monotonic()
        lane.stop()
        dt = time.monotonic() - t0
        stop.set()
        t.join(5)
        with pytest.raises(RuntimeError):
            lane.publish_media("camera", "v", b"x", capture_ms=1)
        c = lane.counters()
        wait_until(lambda: loops_alive() == 0, 0.3)        # ended by stop(), not later
        if lane._clients or len(paho_compat._LOOPS) > loops_before or loops_alive():
            leaks.append((n, len(lane._clients), len(paho_compat._LOOPS) - loops_before,
                          loops_alive()))
        if c["published"] + c["shed"] + c["send_failed"] != offered[0]:
            broken.append((n, offered[0], c))
        if dt > 2.0:
            slow.append((n, round(dt, 2)))
        for lc in list(lane._clients.values()):
            lc.stop()
    print("MEDIA-6 runs 40 left open", leaks, "counters broken", broken, "slow stops", slow)
    assert not leaks, f"a connection was opened after stop(): {leaks}"
    assert not broken and not slow


def test_an_open_that_races_stop_is_refused_and_opens_no_connection(media_broker):
    """``open()`` passed the started check, then ``stop()`` ran to the end before it opened
    the connection: it must raise RuntimeError and leave no connection."""
    broker = media_broker()
    loop_name = f"mqtt-loop-127.0.0.1:{broker.port}"
    lane = _lane(broker.port, "mltest-f26o").start()
    original, fired = lane._require_started, []

    def check():
        original()
        if not fired:
            fired.append(True)
            lane.stop()
    lane._require_started = check
    try:
        with pytest.raises(RuntimeError, match="stopped"):
            lane.open("camera")
        time.sleep(0.3)
        alive = [th for th in threading.enumerate() if th.name == loop_name and th.is_alive()]
        assert fired and lane._clients == {} and not alive, (lane._clients, alive)
    finally:
        for lc in list(lane._clients.values()):
            lc.stop()


def test_stop_returns_within_2_s_on_a_stalled_link(media_broker):
    """The lane's DISCONNECT waits behind a frame a stalled link will not take; ``stop()``
    still returns within 2 s and the lane's network loop ends."""
    from composeio import paho_compat
    broker = media_broker()
    px = Proxy(broker.port)
    loops_before = len(paho_compat._LOOPS)
    lane = _lane(px.port, "mltest-f26s").start()
    try:
        lane.open("camera")
        assert wait_until(lambda: lane.is_connected("camera"))
        time.sleep(0.3)
        lc = _pub_client(lane)
        pin_send_buffer(lc)
        px.stalled.set()
        lane.publish_media("camera", "v", b"z" * BIG, capture_ms=1)
        time.sleep(0.3)
        assert lane._ready("camera", "v") is False, "precondition: the frame is not waiting"
        t0 = time.monotonic()
        lane.stop()
        dt = time.monotonic() - t0
        loop_name = f"mqtt-loop-127.0.0.1:{px.port}"
        alive = wait_until(lambda: not any(th.name == loop_name and th.is_alive()
                                           for th in threading.enumerate()), 0.3)
        print("MEDIA-6s stop took", round(dt, 2), "s; network loop ended", alive)
        assert dt < 2.0, f"stop() took {dt:.1f} s"
        assert alive, "the lane's network loop still runs after stop()"
        assert len(paho_compat._LOOPS) <= loops_before
        assert not lc.snapshot()["connected"]
    finally:
        px.close()
        if lane.started:
            lane.stop()


# ------------------------------------------------- the check and the hand-off are one -------- #

def test_a_reconnect_with_a_smaller_limit_cannot_land_between_the_check_and_paho(media_broker):
    """REQ-MEDIA-OVER-BUDGET-AND-OVERSIZE: a frame over the limit of the connection it is sent
    on never reaches paho. At the moment paho is handed a 600,000-byte frame, another thread
    drops the connection and brings it back announcing Maximum Packet Size 500,000: that must
    wait until paho has the frame. The control: once the new limit is in, the same frame is not
    handed to paho."""
    broker = media_broker()
    lane = _lane(broker.port, "mltest-toctou").start()
    try:
        lane.open("camera")
        assert wait_until(lambda: lane.is_connected("camera"))
        lc = _pub_client(lane)

        class Smaller:
            MaximumPacketSize = 500_000

        def reconnect():
            lc._on_disconnect(lc.client, None, 1)
            lc._on_connect(lc.client, None, {}, 0, Smaller())

        real = lc.client.publish
        handed = []
        other = threading.Thread(target=reconnect, daemon=True)

        def publish_while_it_reconnects(topic, payload, **k):
            if not handed:
                other.start()
                other.join(1.0)
            handed.append((len(payload), lc.max_packet, lc.connected))
            return real(topic, payload, **k)

        lc.client.publish = publish_while_it_reconnects
        topic = "_media/camera/v"
        assert lc.send(topic, b"x" * 600_000) is True
        size, limit_then, up_then = handed[0]
        # paho reconnects only after the disconnect callback returns, so it must not have run
        assert up_then, "the disconnect went through between the check and the hand-off"
        assert limit_then is None or limit_then >= publish_packet_size(topic, size), \
            f"paho was handed {size} bytes when the broker's limit was {limit_then}"
        other.join(5)
        assert lc.max_packet == 500_000                                     # it did land, after
        assert lc.send(topic, b"x" * 600_000) is False and len(handed) == 1  # the control
        assert lc.counts["over_broker_limit"] == 1
    finally:
        lane.stop()


# ------------------------------------------------- stop() with callbacks that block ---------- #

@pytest.mark.parametrize("subscriptions", [1, 3])
def test_stop_returns_within_2_s_when_callbacks_block(media_broker, subscriptions, caplog):
    broker = media_broker()
    lane = _lane(broker.port, "mltest-blocked").start()
    release, running = threading.Event(), []

    def blocked(frame):
        running.append(frame)
        release.wait(30)

    try:
        for i in range(subscriptions):
            lane.subscribe_media("camera", f"v{i}", blocked, max_frame_bytes=1000)
        lane.open("camera")
        assert wait_until(lambda: lane.is_connected("camera"))
        time.sleep(0.3)

        def all_blocked():
            for i in range(subscriptions):
                lane.publish_media("camera", f"v{i}", b"x" * 10, capture_ms=1)
            return len(running) >= subscriptions
        assert wait_until(all_blocked, 10, step=0.1), len(running)
        with caplog.at_level(logging.WARNING, logger="composebus.media"):
            t0 = time.monotonic()
            lane.stop()
            took = time.monotonic() - t0
        assert took < 2.0, f"stop() took {took:.2f} s"
        assert lane.counters()["stuck_callbacks"] == subscriptions
        assert len([r for r in caplog.records if "still runs after stop" in r.getMessage()]) \
            == subscriptions
        lane.stop()                                     # a second stop counts none twice
        assert lane.counters()["stuck_callbacks"] == subscriptions
    finally:
        release.set()
        lane.stop()
