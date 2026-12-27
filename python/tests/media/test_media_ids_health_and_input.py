"""Spec 108, the app side: lane client ids unique per process and role; a refused description
logged once per change; composeio's public names and errors; frame age on a link slower than the
budget; the media health helper and a library relay's health; malformed network input; and the
relay trying its source while a demand lasts. The lane side is in
python/composebus/tests/test_media_lane_budget_and_shedding.py.

Real-broker rows use the throwaway mosquitto of ``media_broker`` (127.0.0.1, a free port).
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from .conftest import (GOLDEN, MEDIA_RATE, App, HeldWhileWritten, RELAY_PATH, load_relay,
                       pin_send_buffer, wait_until)
from .blackbox.mjpeg import Src

REPO = Path(__file__).resolve().parents[3]
LANE_ID = re.compile(r"^(?P<stem>.+)-media-(?P<lane>[a-z][a-z0-9_]*)-(?P<role>pub|sub)-[0-9a-f]{6}$")


def _golden() -> dict:
    return json.loads((GOLDEN / "golden-description.json").read_text())


def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(str(REPO / "python" / p) for p in
                                        ("composebus", "compose_plugins", "."))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["COMPOSEIO_OVERLAY_ENV"] = "none"
    return env


class Throttle:
    """A TCP proxy to the broker that limits the client-to-broker direction of each
    connection to ``rate`` bytes a second (a slow uplink). The other direction is unlimited.

    It keeps to its schedule: a wake that comes late is made up by sending the next chunk at
    once, so the rate is the one asked for and not the machine's sleep latency. The make-up is
    bounded to ``BURST_S`` of the rate, so a long stall does not become a large burst. (Losing
    each late wake, as revision 3.7 did, carried 183 kB/s on an idle Mac and 24 kB/s on a
    loaded one, measured here; on CI's macOS runner, run 51892217126, 14 frames of 32 KB
    arrived in the run, about 42 kB/s by division.) ``carried()`` gives the rate
    the limited direction really moved, for a test to check before it judges what rode on it."""

    #: how far behind its schedule the limited direction may fall and still make it up
    BURST_S = 0.25
    #: bytes read per step; at 250 kB/s one step is 65 ms of the link
    CHUNK = 16384

    def __init__(self, to_port: int, rate: float):
        self.to_port, self.rate = to_port, rate
        self._moved_lock = threading.Lock()
        self.moved = 0                                  # bytes sent on the limited direction
        self.last_at = None                             # monotonic time of its last send
        self._mark = (0, time.monotonic())
        self.srv = socket.socket()
        # On the LISTENING socket, so each accepted one inherits it. Set after accept, macOS lets
        # a loopback buffer grow on (588,160 bytes read back after 0.9 MB); set here it holds at
        # 342,972 on macOS, and Linux applies it (doubled, and no longer autotuned).
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            u = socket.create_connection(("127.0.0.1", self.to_port))
            threading.Thread(target=self._pipe, args=(c, u, self.rate), daemon=True).start()
            threading.Thread(target=self._pipe, args=(u, c, None), daemon=True).start()

    def _pipe(self, a, b, rate):
        nxt = None                                      # when the next byte may go
        try:
            while True:
                d = a.recv(self.CHUNK)
                if not d:
                    break
                if rate:
                    now = time.monotonic()
                    nxt = now if nxt is None else max(nxt, now - self.BURST_S)
                    nxt += len(d) / rate                # a late wake is made up, not lost
                    time.sleep(max(0.0, nxt - time.monotonic()))
                b.sendall(d)
                if rate:
                    self._count(len(d))
        except OSError:
            pass

    def _count(self, n: int) -> None:
        with self._moved_lock:
            self.moved += n
            self.last_at = time.monotonic()

    def mark(self) -> None:
        """Start the count that ``carried`` reads from now."""
        with self._moved_lock:
            self._mark = (self.moved, time.monotonic())

    def moved_since_mark(self) -> int:
        """Bytes the limited direction moved since ``mark()``, by the Throttle's own count."""
        with self._moved_lock:
            return self.moved - self._mark[0]

    def carried(self) -> float:
        """Bytes a second the limited direction moved from ``mark()`` to its last send: the
        link's real rate, while the sender keeps it full."""
        with self._moved_lock:
            moved_at, t_mark = self._mark
            if self.last_at is None or self.last_at <= t_mark:
                return 0.0
            return (self.moved - moved_at) / (self.last_at - t_mark)

    def close(self):
        self.srv.close()


# ---------------------------------------------------------------- client ids ----------- #

def test_lane_client_ids_are_unique_per_process_and_role():
    """<control id>-media-<lane>-<pub|sub>-<short random>; two lane objects with one
    control id never share one. No broker: the ids are read before any connection succeeds."""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    a = MQTTMediaLane("127.0.0.1", 9, media_bytes_per_s=MEDIA_RATE,
                      options=MQTTMediaLaneOptions(client_id="app")).start()
    b = MQTTMediaLane("127.0.0.1", 9, media_bytes_per_s=MEDIA_RATE,
                      options=MQTTMediaLaneOptions(client_id="app")).start()
    try:
        a.open("camera")
        a.subscribe_media("camera", "v640", lambda f: None, max_frame_bytes=100)
        b.open("camera")
        ids = [*a.counters()["lanes"]["camera"]["clients"].values(),
               *b.counters()["lanes"]["camera"]["clients"].values()]
        assert len(ids) == 3 and len(set(ids)) == 3, ids
        roles = sorted(LANE_ID.match(i).group("role") for i in ids)
        assert roles == ["pub", "pub", "sub"]
        assert all(LANE_ID.match(i).group("stem") == "app" for i in ids)
    finally:
        a.stop()
        b.stop()


def _start_cli_relays(broker, srcs):
    """One CLI relay per source, on lane ``camera``, variants r1, r2, ..."""
    return [subprocess.Popen(
        [sys.executable, str(RELAY_PATH), "--url", srcs[i].url,
         "--namespace", f"mltest/r{i + 1}/stream", "--bus", f"mqtt://127.0.0.1:{broker.port}",
         "--media-bytes-per-s", "5000000", "--lane", "camera", "--variant", f"r{i + 1}",
         "--fps", "20"], env=_child_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True) for i in range(len(srcs))]


def _stop_cli_relays(procs):
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate(timeout=10)


def _assert_four_lane_ids_each_relay_stem_its_control_id(broker):
    """Four distinct lane ids on lane ``camera``; the two relays' stems are their control
    connections' ids."""
    ids = broker.clients()
    lane_ids = [i for i in ids if "-media-" in i]
    controls = {i for i in ids if "-media-" not in i}
    assert len(set(lane_ids)) == len(lane_ids) == 4, lane_ids
    for i in lane_ids:
        m = LANE_ID.match(i)
        assert m is not None and m.group("lane") == "camera", i
    relay_stems = {LANE_ID.match(i).group("stem") for i in lane_ids
                   if LANE_ID.match(i).group("stem") != "composeio"}
    assert len(relay_stems) == 2 and relay_stems <= controls, (relay_stems, controls)
    return lane_ids


def test_a_producer_a_subscriber_and_two_cli_relays_on_one_lane_all_deliver(media_broker):
    """A producer, a subscriber and two CLI relays run on lane `camera` of one broker and all
    deliver. The fault it catches: equal default ids for a producer and a subscriber evict each
    other (0 of 108 frames), and two CLI relays would share `media-relay-media-relay`."""
    from composeio.media import DemandPublisher
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    srcs = [Src(fps=20), Src(fps=20)]
    procs = _start_cli_relays(broker, srcs)
    prod = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6).start()
    view = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6).start()
    app = App(broker.port, "mltest-viewer")
    n = {"v640": 0, "r1": 0, "r2": 0}
    lock = threading.Lock()

    def count(variant):
        def cb(frame):
            with lock:
                n[variant] += 1
        return cb

    demands = []
    try:
        for v in n:
            view.subscribe_media("camera", v, count(v), max_frame_bytes=65536)
        prod.open("camera")
        demands = [DemandPublisher(app.bus, f"mltest/r{i}/stream", "viewer", f"r{i}").start()
                   for i in (1, 2)]
        assert wait_until(lambda: n["r1"] and n["r2"], 20), f"a relay never arrived: {n}"
        before, t0, offered = dict(n), time.monotonic(), 0
        while time.monotonic() - t0 < 8.0:
            prod.publish_media("camera", "v640", b"\xff\xd8" + bytes(2000), capture_ms=1)
            offered += 1
            time.sleep(0.05)
        time.sleep(0.5)
        with lock:
            got = {v: n[v] - before[v] for v in n}
        up = prod.is_connected("camera") and view.is_connected("camera")
        log = broker.log_text()
        takeovers = log.count("session taken over")         # mosquitto 2.x wording
        print("MEDIA-1 offered", offered, "got", got, "takeovers", takeovers, "lane ids",
              [i for i in broker.clients() if "-media-" in i])
        assert takeovers == 0, f"a client was evicted {takeovers} times"
        assert up, "the producer's or the subscriber's lane connection is down"
        assert got["v640"] >= 0.9 * offered
        assert got["r1"] >= 0.7 * 20 * 8 and got["r2"] >= 0.7 * 20 * 8
        _assert_four_lane_ids_each_relay_stem_its_control_id(broker)
    finally:
        for d in demands:
            d.stop()
        prod.stop()
        view.stop()
        app.stop()
        _stop_cli_relays(procs)


# ---------------------------------------------------------------- refusal logged ------- #

def test_a_refused_description_is_logged_once_per_change(caplog):
    """REQ-MEDIA-DESCRIPTION-PUBLICATION: a subscriber writes the
    MediaDescriptorError message, naming the field and the rule, once per change."""
    from composebus.bus import ComposeIOBus
    from composebus.namespace import Scope
    from composeio.media import DescriptionReader
    bus = ComposeIOBus(bus_id="mltest-reader")
    ns = "mltest/camera/feed/porch/stream"
    bus.register_namespace(ns, "json", scope=Scope.LOCAL)
    reader = DescriptionReader(bus, ns)
    g = _golden()

    def bad_kind(t):
        c = copy.deepcopy(g)
        c["variants"][1]["transport"] = {"kind": "ftp", "url": "ftp://h/x"}
        c["updated_at"] = t
        return c

    def bad_width(t):
        c = copy.deepcopy(g)
        c["variants"][0]["width"] = 0
        c["updated_at"] = t
        return c

    def refusals():
        return [r.getMessage() for r in caplog.records
                if r.name == "composeio.media" and "refused" in r.getMessage()]

    with caplog.at_level(logging.WARNING, logger="composeio.media"):
        bus.publish_state(ns, bad_kind(1.0))
        bus.publish_state(ns, bad_kind(2.0))            # the same refusal again: not logged
        assert reader.descriptor is None
        assert len(refusals()) == 1
        assert "variants[1].transport.kind" in refusals()[0] and "'ftp'" in refusals()[0]
        assert ns in refusals()[0]
        bus.publish_state(ns, bad_width(3.0))           # another refusal: logged
        assert len(refusals()) == 2 and "variants[0].width" in refusals()[1]
        bus.publish_state(ns, dict(g, updated_at=4.0))  # accepted: nothing logged
        assert reader.descriptor is not None and reader.descriptor.updated_at == 4.0
        assert len(refusals()) == 2
        bus.publish_state(ns, bad_width(5.0))           # after a change, logged again
        assert len(refusals()) == 3
    assert reader.counters() == {"descriptions_accepted": 1, "descriptions_refused": 4}
    reader.close()
    bus.publish_state(ns, bad_kind(6.0))
    assert reader.counters()["descriptions_refused"] == 4


# ---------------------------------------------------------------- composeio surface ---- #

def test_composeio_public_names_and_errors():
    """`outranked`; DemandTracker.counters() with skipped_no_demand and
    ignored_demand; ValueError naming the budget for an MQTT lane built without it;
    connect_failures in the lane's counters()."""
    from composebus.bus import ComposeIOBus
    from composeio.media import (DemandTracker, Envelope, MediaDescriptor, choose_variant)
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    g = _golden()
    two = dict(g, variants=[g["variants"][0], dict(g["variants"][0], id="v640b")])
    ch = choose_variant(MediaDescriptor.parse(two),
                        Envelope({"jpeg"}, 640, 480, 30, 65536, {"bus"}))
    assert ch.variant.id == "v640" and dict(ch.rejected) == {"v640b": "outranked"}
    bus = ComposeIOBus(bus_id="mltest-tracker")
    tr = DemandTracker(bus, "mltest/x", g)
    assert tr.counters() == {"skipped_no_demand": 0, "ignored_demand": 0}
    assert tr.gate("v640") is False
    tr._on_record("mltest/x/demand/a", {"variant": "nope", "until": 1.0}, None)
    assert tr.counters() == {"skipped_no_demand": 1, "ignored_demand": 1}
    with pytest.raises(ValueError, match="media_bytes_per_s"):
        MQTTMediaLane("127.0.0.1", 9, options=MQTTMediaLaneOptions(client_id="mltest-rate"))
    lane = MQTTMediaLane("127.0.0.1", 9, media_bytes_per_s=1e6,
                         options=MQTTMediaLaneOptions(client_id="mltest-rate", reconnect_min_delay_s=0.1, reconnect_max_delay_s=0.2)).start()
    try:
        assert lane.counters()["connect_failures"] == 0
        lane.open("camera")
        assert wait_until(lambda: lane.counters()["connect_failures"] > 0, 10)
    finally:
        lane.stop()


# ---------------------------------------------------------------- slow link ------------ #

#: the frame the age test sends: 32,768 codec bytes on _media/camera/v640
_AGE_TOPIC, _AGE_DATA = "_media/camera/v640", 32768


def _check_the_link_was_the_one_asked(px, subscription, rate, carried):
    """The age test's link, judged once the lane is known to have kept it fed (it held a frame
    back only while paho had one unwritten). First the Throttle's own count against what
    arrived through it, so a proxy that miscounts cannot pass for a link of the asked rate;
    then its rate, which is then the machine's alone."""
    from composebus.media import HEADER_LENGTH
    from composeio.media_lane_mqtt import publish_packet_size
    packet = publish_packet_size(_AGE_TOPIC, HEADER_LENGTH + _AGE_DATA)
    moved = px.moved_since_mark()
    arrived = subscription.counters()["received"] * packet
    # what is still on its way (the broker, the subscriber's socket) is a frame or two
    assert abs(moved - arrived) <= 3 * packet, (
        f"the Throttle counted {moved} bytes moved, and {arrived} arrived through it "
        f"({arrived // packet} frames of {packet}): its count, and so its rate, is wrong")
    assert 0.85 * rate <= carried <= 1.15 * rate, (
        f"the Throttle carried {carried:.0f} B/s, not {rate}, while the lane kept it fed: the "
        f"machine moved the link slower than asked, so the age would be the machine's")

def test_on_a_link_slower_than_the_budget_frame_age_stays_bounded(media_broker):
    """Uplink throttled to 250 kB/s, budget 2 MB/s, 30 fps of 32 KB for 10 s. With every frame
    handed to paho the received age rises without limit (to 8 s, 216 packets queued in paho,
    shed 0). Here paho holds at most one frame, shed rises, and the age stops growing: what is
    left is the path's own buffer (RISK-MEDIA-AGE-PLATEAU), which levels off in the first
    seconds. The test fixes that buffer so it cannot keep growing: the publishing socket's send
    buffer is pinned to 64 KB (Linux reports 128 KB) and the proxy asks 64 KB of receive buffer
    (Linux 128 KB; macOS holds about 343 KB on loopback), so the age levels off at about 1 to
    3 s on either system. Left to the OS, the send buffer autotunes, to about 0.5 MB on macOS
    and toward 4 MB on Linux, where the plateau lies past this run's 10 s and the age was still
    rising at 8 s (CI run 51873651820). The age is judged only on the link the test asked for,
    and only once the lane is known not to be the slow part: the lane held a frame back only
    while paho had one unwritten (so it kept the link fed); the Throttle's own byte count
    matches the frames that arrived through it (so its rate can be believed); and that rate is
    within 15 per cent of 250 kB/s, else the age would be the machine's. (On CI's macOS runner,
    run 51892217126, 14 frames arrived through the old Throttle: about 42 kB/s by division.)"""
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    rate = 250_000
    px = Throttle(broker.port, rate)
    pub = MQTTMediaLane("127.0.0.1", px.port, media_bytes_per_s=2e6,
                        options=MQTTMediaLaneOptions(client_id="mltest-slow-p")).start()
    sub = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=2e6,
                        options=MQTTMediaLaneOptions(client_id="mltest-slow-s")).start()
    ages = []                                            # (seconds into the run, age_ms)
    t0 = [time.monotonic()]
    subscription = sub.subscribe_media(
        "camera", "v640", lambda f: ages.append((time.monotonic() - t0[0], f.age_ms)),
        max_frame_bytes=40000)
    held = HeldWhileWritten(pub)
    try:
        pub.open("camera")
        assert wait_until(lambda: pub.is_connected("camera") and sub.is_connected("camera"), 10)
        time.sleep(0.5)
        queued, shed_at = [], {}
        publishing = next(lc for key, lc in pub._clients.items()     # the publishing client
                          if key in ("camera", ("camera", "pub")))
        paho = publishing.client
        pin_send_buffer(publishing)
        connects = publishing.snapshot()["connects"]
        t0[0] = time.monotonic()
        px.mark()
        for i in range(300):
            pub.publish_media("camera", "v640", b"\xff\xd8" + bytes(_AGE_DATA - 2),
                              capture_ms=int(time.time() * 1000))
            queued.append(len(paho._out_packet))
            if i in (149, 299):
                shed_at[i] = pub.counters()["shed"]
            time.sleep(max(0.0, t0[0] + (i + 1) / 30 - time.monotonic()))
        time.sleep(1.0)
        carried = px.carried()
        late = [a for t, a in ages if t >= 6.0]
        early = [a for t, a in ages if 2.0 <= t < 5.0]
        print("MEDIA-5 received", len(ages), "early max", max(early, default=None),
              "late max", max(late, default=None), "late median",
              statistics.median(late) if late else None, "max queued", max(queued),
              "shed", shed_at, "carried", round(carried), pub.counters())
        snap = publishing.snapshot()
        assert snap["connects"] == connects and snap["connected"], \
            f"the publishing connection was replaced, so its send buffer is no longer pinned: {snap}"
        # the lane's own claims first: they hold at any link rate
        assert max(queued) <= 1, f"paho held {max(queued)} frames not yet sent"
        assert 0 < shed_at[149] < shed_at[299], shed_at
        held.check()                       # the lane kept the link fed: it is not the slow part
        # then the link: the age below is the path's buffer over THIS rate
        _check_the_link_was_the_one_asked(px, subscription, rate, carried)
        assert len(late) >= 10, "too few frames arrived to judge the age"
        assert statistics.median(late) <= statistics.median(early) + 1000, "the age grows"
        assert max(late) <= 6000, f"frame age is not bounded: {max(late)} ms"
    finally:
        pub.stop()
        sub.stop()
        px.close()


# ---------------------------------------------------------------- health --------------- #

def test_the_health_helper_holds_every_counter_kind():
    """Every counter of the app's lanes, subscriptions, demand trackers, relays and
    description readers is in <app>/health/media."""
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane
    from composeio.media import DemandTracker, DescriptionReader, MediaHealth
    bus = ComposeIOBus(bus_id="mltest-health")
    lane = InProcessMediaLane(MEDIA_RATE).start()
    sub = lane.subscribe_media("cam", "v640", lambda f: None, max_frame_bytes=100)
    tr = DemandTracker(bus, "mltest/h", _golden())
    rd = DescriptionReader(bus, "mltest/h")

    class FakeRelay:
        def counters(self):
            return {"frames": 3, "source_failures": 1}

    h = MediaHealth(bus, "mltest-app")
    h.add_lane("cam", lane)
    h.add_subscription("cam/v640", sub)
    h.add_tracker("mltest/h", tr)
    h.add_reader("mltest/h", rd)
    h.add_relay("porch", FakeRelay())
    h.publish()
    snap = bus.get_state("mltest-app/health/media")
    assert set(snap) == {"lanes", "subscriptions", "trackers", "readers", "relays", "refused"}
    assert set(snap["lanes"]["cam"]) >= {"published", "shed", "send_failed", "connect_failures"}
    assert set(snap["subscriptions"]["cam/v640"]) >= {
        "received", "delivered", "superseded", "dropped_oversize", "dropped_malformed",
        "dropped_out_of_order", "late", "present_at_degraded", "stalled", "last_age_ms"}
    assert snap["trackers"]["mltest/h"] == {"skipped_no_demand": 0, "ignored_demand": 0}
    assert snap["readers"]["mltest/h"] == {"descriptions_accepted": 0,
                                           "descriptions_refused": 0}
    assert snap["relays"]["porch"] == {"frames": 3, "source_failures": 1}
    lane.stop()


def test_a_library_relay_publishes_its_health_without_the_app_starting_it(media_broker):
    """A MediaRelay used as a library publishes its health/media from start() to stop(),
    without its app calling health.start() (the fault: only the CLI started it)."""
    from composeio.media import DemandPublisher
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    from .conftest import RawWatcher
    broker = media_broker()
    src = Src(fps=20)
    app, viewer = App(broker.port, "mltest-relayapp"), App(broker.port, "mltest-v")
    lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6,
                         options=MQTTMediaLaneOptions(client_id="mltest-relayapp"))
    relay_mod = load_relay()
    relay = relay_mod.MediaRelay(app.bus, lane,
                                 relay_mod.MediaRelayTarget("mltest/hr/stream", "test", "relay"),
                                 relay_mod.mjpeg_source(src.url, 640, 480, 30, 65536))
    w = RawWatcher(broker.port, "#", client_id="mltest-health-watch")
    relay.start()
    d = DemandPublisher(viewer.bus, "mltest/hr/stream", "v", "relay").start()
    try:
        def health():
            for topic, payload, *_ in reversed(w.snapshot()):
                if topic.endswith("mltest-relayapp/health/media/test/relay"):   # its own name
                    v = json.loads(payload)
                    return v.get("val", v)
            return None
        assert wait_until(lambda: health() is not None
                          and health()["relays"].get("mltest/hr/stream", {}).get("frames", 0) > 0,
                          15), f"no health/media with relay frames: {health()}"
        h = health()
        assert set(h["lanes"]["test"]) >= {"published", "shed", "send_failed", "connect_failures"}
        assert set(h["trackers"]["mltest/hr/stream"]) == {"skipped_no_demand", "ignored_demand"}
        assert set(h["relays"]["mltest/hr/stream"]) >= {"frames", "source_failures",
                                                         "source_connections"}
    finally:
        d.stop()
        relay.stop()
        lane.stop()
        w.close()
        app.stop()
        viewer.stop()


# ---------------------------------------------------------------- malformed input ------ #

_ODD_VALUES = [None, True, False, 0, -1, 10 ** 400, -10 ** 400, 1e308, float("inf"),
               float("nan"), "", "x", "\ud800", "a" * 600, [], [[[]]], {}, {"a": {"b": []}},
               "http://[", "http://h:99999/x", "http://h:abc/x", "rtsp://[::1", 1.5, "@"]


def _walk(obj, path=()):
    yield path
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, path + (k,))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, path + (i,))


def _set(obj, path, value):
    for p in path[:-1]:
        obj = obj[p]
    obj[path[-1]] = value


def _malformed_cases(g):
    """(label, value, input): every leaf of ``g`` replaced by each odd value, then the key,
    nesting, recursion and encoding cases."""
    cases = []
    for path in _walk(g):
        if not path:
            continue
        for v in _ODD_VALUES:
            c = copy.deepcopy(g)
            _set(c, path, v)
            cases.append((path, v, c))
    c = copy.deepcopy(g)
    c[1] = 2
    cases.append(("int key", None, c))
    cases.append(("deep text", None, "[" * 50000 + "]" * 50000))     # over the text cap
    cases.append(("deep text under the cap", None, "[" * 30000 + "]" * 30000))  # RecursionError
    cases.append(("deep object", None, {"schema": [[[[[[[[[[]]]]]]]]]]}))
    deep = []
    for _ in range(5000):
        deep = [deep]
    cases.append(("deep list", None, dict(g, variants=deep)))
    for _ in range(95000):
        deep = [deep]
    cases.append(("deeper list", None, dict(g, variants=deep)))         # RecursionError in dumps
    cases.append(("bytes not utf-8", None, b"\xff\xfe"))
    return cases


def test_malformed_network_input_raises_only_media_descriptor_error():
    """Malformed network input raises only MediaDescriptorError: five malformed descriptions,
    the overflow and recursion cases, and every leaf of the golden description replaced by each
    odd value."""
    from composeio.media import MediaDescriptor, MediaDescriptorError, parse_demand
    g = _golden()
    cases = _malformed_cases(g)
    other = []
    for label, v, case in cases:
        try:
            MediaDescriptor.parse(case)
        except MediaDescriptorError:
            pass
        except Exception as exc:                       # noqa: BLE001 - any other type fails
            other.append((label, repr(v)[:40], type(exc).__name__))
    assert not other, other[:20]
    for path, value, key in ((("variants", 1, "transport", "url"), "http://[",
                              "variants[1].transport.url"),
                             (("variants", 0, "max_fps"), 10 ** 400, "variants[0].max_fps"),
                             (("updated_at",), 10 ** 400, "updated_at")):
        c = copy.deepcopy(g)
        _set(c, path, value)
        with pytest.raises(MediaDescriptorError, match=re.escape(key)):
            MediaDescriptor.parse(c)                   # the message names the field
    for until in (10 ** 400, float("inf"), float("nan"), -1, "1", True, None, [1]):
        assert parse_demand({"variant": "v640", "until": until}) is None
    assert parse_demand({"variant": "v640", "until": 1.0}) == ("v640", 1.0)


# ---------------------------------------------------------------- relay recovery ----------- #

def test_relay_tries_its_source_while_demand_lasts_and_never_without(media_broker):
    """Demand is intent, independent of live. A viewer keeps its
    demand while the stream shows stopped; the relay tries its source whenever a live demand
    exists and sets live from the result; with no demand it makes no attempt."""
    from composeio.media import DemandPublisher
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    broker = media_broker()
    src = Src(fps=20)
    app, viewer = App(broker.port, "mltest-rr"), App(broker.port, "mltest-rrv")
    lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6,
                         options=MQTTMediaLaneOptions(client_id="mltest-rr"))
    relay_mod = load_relay()
    relay = relay_mod.MediaRelay(app.bus, lane,
                                 relay_mod.MediaRelayTarget("mltest/rr/stream", "test", "relay"),
                                 relay_mod.mjpeg_source(src.url, 640, 480, 30, 65536))
    relay.start()
    vlane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6,
                          options=MQTTMediaLaneOptions(client_id="mltest-rrv")).start()
    got = []
    vlane.subscribe_media("test", "relay", lambda f: got.append(f.sequence), max_frame_bytes=65536)
    live = lambda: relay._publisher.descriptor.live      # noqa: E731
    d = DemandPublisher(viewer.bus, "mltest/rr/stream", "v", "relay").start()
    try:
        assert wait_until(lambda: len(got) > 20, 15)
        src.mode = "close"                                  # the camera dies
        assert wait_until(lambda: not live(), 8)
        conns = src.conns
        time.sleep(3.0)
        assert src.conns > conns, "the relay stopped trying while demand lasted"
        src.mode = "run"                                    # the camera returns
        n = len(got)
        assert wait_until(lambda: live() and len(got) > n + 10, 10), "no recovery under demand"
        d.stop()                                            # the viewer stops wanting it
        assert wait_until(lambda: src.open == 0, 25)
        conns = src.conns
        src.mode = "close"
        time.sleep(4.0)
        assert src.conns == conns, "the relay probed its source with no demand"
    finally:
        d.stop()
        relay.stop()
        lane.stop()
        vlane.stop()
        app.stop()
        viewer.stop()
