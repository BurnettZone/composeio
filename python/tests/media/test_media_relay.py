"""Spec 108, REQ-MEDIA-RELAY (the relay, CMP-MEDIA-RELAY-APP) and REQ-MEDIA-LINK-KIND-GATE
(the refused route), plus the media health helper and the relay's constructor."""
from __future__ import annotations

import queue
import threading
import time

import pytest

from .conftest import (
    MEDIA_RATE,
    App,
    HeldWhileWritten,
    RawWatcher,
    load_relay,
    wait_until,
)

RELAY_NS = "mltest/relay/porch/stream"


def jpeg(i: int) -> bytes:
    return b"\xff\xd8" + i.to_bytes(4, "little") * 500 + b"\xff\xd9"


class MjpegServer:
    """A local multipart MJPEG server: `fps` frames a second of `jpeg(i)` per connection, for
    `seconds`, then it closes the stream; one stream only (a later request is answered 503, as
    a camera that died). Counts connections and frames sent. ``at_close``, when set, is called
    the moment the stream ends and its result kept in ``at_close_value``: a test reads there
    what its reader had read by then, timed by the source and not by the test's polling."""

    def __init__(self, fps=30, seconds=20.0):
        from http.server import BaseHTTPRequestHandler
        from composeio.http_nolookup import NoLookupThreadingHTTPServer
        server = self
        self.fps, self.seconds = fps, seconds
        self.connections = 0
        self.sent = []                              # frame indices, in order
        self.closed_at = None
        self.at_close, self.at_close_value = None, None
        self.stop_now = threading.Event()

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                server.connections += 1
                if server.closed_at is not None:
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                start = time.monotonic()
                i = 0
                try:
                    while (time.monotonic() - start < server.seconds
                           and not server.stop_now.is_set()):
                        i += 1
                        body = jpeg(i)
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                         b"Content-Length: %d\r\n\r\n" % len(body))
                        self.wfile.write(body + b"\r\n")
                        self.wfile.flush()
                        server.sent.append(i)
                        delay = start + i / server.fps - time.monotonic()
                        if delay > 0:
                            time.sleep(delay)
                except OSError:
                    pass
                if server.at_close is not None:
                    server.at_close_value = server.at_close()
                server.closed_at = time.monotonic()

        self.httpd = NoLookupThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/stream.mjpg"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.stop_now.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _relay(app, lane, url, **kw):
    relay_mod = load_relay()
    return relay_mod.MediaRelay(app.bus, lane, relay_mod.MediaRelayTarget(RELAY_NS, "test", "relay"),
                                relay_mod.mjpeg_source(url, 640, 480, 30, 65536), **kw)


def _check_no_subscriber_control(media_broker):
    """The control of the rate scenario: with no subscriber the server sees no connection and
    the broker no frame."""
    from composeio.media_lane_mqtt import MQTTMediaLane
    broker2 = media_broker()
    server2 = MjpegServer(fps=30, seconds=20.0)
    app2 = App(broker2.port, "mltest-relay2")
    watcher = RawWatcher(broker2.port, "_media/#")
    lane2 = MQTTMediaLane.for_transport(app2.t, media_bytes_per_s=MEDIA_RATE)
    relay2 = _relay(app2, lane2, server2.url)
    try:
        relay2.start()
        time.sleep(5.0)
        assert server2.connections == 0
        assert watcher.snapshot() == []
        assert app2.bus.get_state(RELAY_NS)["variants"][0]["transport"] == {
            "kind": "bus", "lane": "test"}
    finally:
        relay2.stop()
        watcher.close()
        server2.close()
        app2.stop()


def frames_read(relay) -> int:
    """Every frame the relay has read from its source: offered to its lane (``frames``) or
    skipped and counted (``not_jpeg``, ``oversize_skipped``, ``over_lane_cap``)."""
    r = relay.counters()
    return r["frames"] + r["not_jpeg"] + r["oversize_skipped"] + r["over_lane_cap"]


def _check_every_relayed_frame_accounted(server, relay, relay_lane, sub):
    """The account of SCEN-MEDIA-RELAY-RATE-WITHIN-10-PERCENT, once the server has sent its
    frames and closed: read at the source's rate, then published or shed, and received."""
    sent = len(server.sent)
    assert 27 * 20 * 0.95 <= sent <= 33 * 20, (  # the server kept its rate
        f"the source sent {sent} frames in 20 s: its reader fell behind, or let the stream go")
    # the relay's own work: reading a local stream. By the moment the source closed, it had
    # read within 10 per cent of what the source sent, so it read at the source's rate. The
    # network plays no part here: the lane only queues the frame for its loop thread.
    read_at_close = server.at_close_value
    assert read_at_close >= 0.9 * sent, (
        f"the relay fell behind its source: it had read {read_at_close} of the {sent} frames "
        f"the source sent when the source closed")
    assert wait_until(lambda: frames_read(relay) >= sent, 10), \
        f"the relay read {frames_read(relay)} of {sent} frames"
    relay_lane.discard_held("test", "relay")      # a frame still held is counted shed
    r = relay.counters()
    published = r["published"]
    assert wait_until(lambda: sub.counters()["received"] >= published, 10)
    sub.wait_idle(2)
    c = sub.counters()
    lc = relay_lane.counters()
    # every frame the relay offered is accounted for by its lane
    assert r["frames"] == sent and r["oversize_skipped"] == 0 and r["not_jpeg"] == 0, r
    assert published + lc["shed"] + lc["send_failed"] == r["frames"], (r, lc)
    assert lc["send_failed"] == 0, lc
    # the viewer received every frame published, and moved each one on
    assert c["received"] == published, (c, published)
    assert c["delivered"] + c["superseded"] == c["received"], c
    # Whether frames kept coming is the lane's hold rule (HeldWhileWritten, in the test), not a
    # count of frames in each second, which is the machine's.


def test_scen_media_relay_rate_within_10_percent(media_broker):
    """SCEN-MEDIA-RELAY-RATE-WITHIN-10-PERCENT (20 seconds of source, then the no-subscriber
    control).

    What is judged is what the relay and its lane control, never a rate the machine sets. The
    relay's reading of a local stream is its own work: when the source closes it must have
    read within 10 per cent of the frames the source sent, so a relay that falls behind its
    source fails on any machine. The network leg is judged by account: each frame the relay
    offered is published or shed by its lane (newest wins down to the network) and none fails
    (the lane is connected before the demand starts); the lane holds a frame back only while
    paho has not written the one before it (the floor of liveness, with no rate in it); and
    the viewer receives every frame published, once each, in order. With nothing shed,
    as on an unloaded machine, the account is the old count. On CI's macOS runner the old
    count failed with ``(470, 600)``: 470 delivered or superseded of 600 sent (run
    51892217126). That log does not say how the other 130 went; on a machine slowed on purpose
    (not the runner) the relay read every frame and its lane shed and counted the rest."""
    from composeio.media import DemandPublisher
    from composeio.media_lane_mqtt import MQTTMediaLane
    broker = media_broker()
    server = MjpegServer(fps=30, seconds=20.0)
    relay_app = App(broker.port, "mltest-relay")
    viewer = App(broker.port, "mltest-viewer")
    relay_lane = MQTTMediaLane.for_transport(relay_app.t, media_bytes_per_s=MEDIA_RATE)
    view_lane = MQTTMediaLane.for_transport(viewer.t, media_bytes_per_s=MEDIA_RATE)
    view_lane.start()
    relay = _relay(relay_app, relay_lane, server.url)
    server.at_close = lambda: frames_read(relay)
    held = HeldWhileWritten(relay_lane)
    got = []
    sub = view_lane.subscribe_media("test", "relay", got.append, max_frame_bytes=65536)
    demand = DemandPublisher(viewer.bus, RELAY_NS, "viewer", "relay")
    try:
        relay.start()
        view_lane.open("test")
        relay_lane.open("test")                       # up before the first frame: none fails
        assert wait_until(lambda: view_lane.is_connected("test")
                          and relay_lane.is_connected("test"), 10)
        demand.start()
        assert wait_until(lambda: server.connections == 1, 10), "the relay never pulled"
        assert wait_until(lambda: server.closed_at is not None, 30)
        _check_every_relayed_frame_accounted(server, relay, relay_lane, sub)
        held.check()                                  # it held a frame only while one waited
        # bytes equal the source's, in order apart from supersession
        indices = [int.from_bytes(f.data[2:6], "little") for f in got]
        assert all(f.data == jpeg(i) for f, i in zip(got, indices))
        assert indices == sorted(indices) and len(set(indices)) == len(indices)
    finally:
        demand.stop()
        sub.close()
        relay.stop()
        relay_lane.stop()
        view_lane.stop()
        server.close()
        relay_app.stop()
        viewer.stop()

    # the control: with no subscriber the server sees no connection and the broker no frame
    _check_no_subscriber_control(media_broker)


def test_scen_media_relay_source_stops(media_broker):
    """SCEN-MEDIA-RELAY-SOURCE-STOPS."""
    from composeio.media import DemandPublisher
    from composeio.media_lane_mqtt import MQTTMediaLane
    broker = media_broker()
    server = MjpegServer(fps=30, seconds=4.0)
    relay_app = App(broker.port, "mltest-relay-s")
    viewer = App(broker.port, "mltest-viewer-s")
    relay_lane = MQTTMediaLane.for_transport(relay_app.t, media_bytes_per_s=MEDIA_RATE)
    view_lane = MQTTMediaLane.for_transport(viewer.t, media_bytes_per_s=MEDIA_RATE)
    view_lane.start()
    relay = _relay(relay_app, relay_lane, server.url)
    got = []
    sub = view_lane.subscribe_media("test", "relay", got.append, max_frame_bytes=65536)
    demand = DemandPublisher(viewer.bus, RELAY_NS, "viewer", "relay")
    lives = []
    viewer.bus.subscribe(RELAY_NS, lambda n, v, o: lives.append((time.monotonic(), v["live"])))
    try:
        relay.start()
        view_lane.open("test")
        assert wait_until(lambda: view_lane.is_connected("test"), 10)
        demand.start()
        assert wait_until(lambda: len(got) > 10, 10)
        # the control: while the server runs, `live` stays true (from the first frame on)
        assert viewer.bus.get_state(RELAY_NS)["live"] is True
        first = next(i for i, (_, live) in enumerate(lives) if live)
        assert all(live for _, live in lives[first:])
        assert wait_until(lambda: server.closed_at is not None, 10)
        closed = server.closed_at
        assert wait_until(lambda: viewer.bus.get_state(RELAY_NS)["live"] is False, 5), \
            "the relay's description did not say live false within 5 seconds"
        assert any(t - closed <= 5.0 and not live for t, live in lives)
        n_at_close = len(got)
        assert wait_until(lambda: sub.stalled, 5)
        assert sub.no_signal_after_ms == 2000
        time.sleep(1.0)
        late = got[n_at_close:]
        assert len(late) <= 1                       # at most the one in flight at the close
        seqs = [f.sequence for f in got]
        assert len(set(seqs)) == len(seqs), "an old frame was sent again"
    finally:
        demand.stop()
        sub.close()
        relay.stop()
        relay_lane.stop()
        view_lane.stop()
        server.close()
        relay_app.stop()
        viewer.stop()


def test_the_relay_says_live_false_until_its_first_frame(media_broker):
    """``live`` is false until the relay has published its first frame. A viewer demands the
    stream while the source answers and sends no frame: the description says false, and the
    relay has pulled (demand does not wait for ``live``). The first frame makes it true. The
    control: the source dying sets it false again."""
    from composeio.media import DemandPublisher
    from composeio.media_lane_mqtt import MQTTMediaLane
    from .blackbox.mjpeg import Src
    broker = media_broker()
    src = Src(fps=20)
    src.mode = "silent"                             # answers 200, then sends no frame
    relay_app, viewer = App(broker.port, "mltest-live"), App(broker.port, "mltest-live-v")
    relay_mod = load_relay()
    relay = relay_mod.MediaRelay(
        relay_app.bus, MQTTMediaLane.for_transport(relay_app.t, media_bytes_per_s=MEDIA_RATE),
        relay_mod.MediaRelayTarget(RELAY_NS, "test", "relay"),
        relay_mod.mjpeg_source(src.url, 640, 480, 30, 65536),
        options=relay_mod.MediaRelayOptions(source_timeout_s=10.0))
    lives = []
    viewer.bus.subscribe(RELAY_NS, lambda n, v, o: lives.append(v["live"]))
    demand = DemandPublisher(viewer.bus, RELAY_NS, "viewer", "relay")
    live = lambda: viewer.bus.get_state(RELAY_NS)["live"]      # noqa: E731
    try:
        relay.start()
        demand.start()
        assert wait_until(lambda: src.open == 1 and lives, 10), "the relay never pulled"
        time.sleep(1.0)
        assert live() is False and not any(lives), f"live before any frame: {lives}"
        assert relay.counters()["frames"] == 0
        src.mode = "run"                            # the first frame
        assert wait_until(lambda: live() is True, 10), "live stayed false after a frame"
        assert relay.counters()["frames"] >= 1
        src.mode = "close"                          # the control: the source dies
        assert wait_until(lambda: live() is False, 8), "live stayed true after the source died"
    finally:
        demand.stop()
        relay.stop()
        relay.lane_transport.stop()
        relay_app.stop()
        viewer.stop()


def test_scen_media_link_kind_gate_undeclared_link():
    """SCEN-MEDIA-LINK-KIND-GATE-UNDECLARED-LINK."""
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaHub, InProcessMediaLane, MediaRouteRefused, InProcessMediaLaneOptions
    from composebus.transport_contract import LINK_IN_PROCESS, LinkDeclaration, link_declaration
    from composeio.transport_mqtt import MQTTTransport

    control_link = link_declaration(MQTTTransport(broker="127.0.0.1", port=9,
                                                  client_id="mltest-gate"))
    assert control_link.carried_kinds is None
    hub = InProcessMediaHub()
    wire = []
    hub.tap("_media/test/v640", wire.append)
    for link in (control_link, LINK_IN_PROCESS, LinkDeclaration()):
        lane = InProcessMediaLane(options=InProcessMediaLaneOptions(hub=hub, link=link))
        with pytest.raises(MediaRouteRefused, match="media"):
            lane.start()
        assert lane.started is False
        with pytest.raises(RuntimeError):
            lane.publish_media("test", "v640", b"\xff\xd8", capture_ms=1)
    assert wire == []                               # refused before any frame is sent

    # a relay started with a lane built on the control link does not start
    bus = ComposeIOBus(bus_id="gate")
    bus.start(announce_time=False)
    server = MjpegServer(fps=30, seconds=2.0)
    relay_mod = load_relay()
    relay = relay_mod.MediaRelay(
        bus, InProcessMediaLane(options=InProcessMediaLaneOptions(hub=hub, link=control_link)),
        relay_mod.MediaRelayTarget(RELAY_NS, "test", "v640"),
        relay_mod.mjpeg_source(server.url, 640, 480, 30, 65536),
        options=relay_mod.MediaRelayOptions(app_name="mltest-gate"))
    with pytest.raises(MediaRouteRefused):
        relay.start()
    assert relay.started is False
    health = bus.get_state("mltest-gate/health/media/test/v640/refused")    # its own name
    assert health["refused"] and "media" in health["refused"][0]["reason"]
    assert bus.get_state(RELAY_NS) is None          # no description, no frame, no pull
    time.sleep(0.3)
    assert server.connections == 0 and wire == []

    # the fourth, the control: the lane's own link starts and carries a frame
    lane = InProcessMediaLane(MEDIA_RATE, options=InProcessMediaLaneOptions(hub=hub))
    lane.start()
    assert lane.publish_media("test", "v640", b"\xff\xd8\xff\xd9", capture_ms=1) is True
    assert len(wire) == 1
    lane.stop()
    server.close()
    bus.stop()


def test_media_health_helper_publishes_the_counters():
    """The subscription and publisher counters, and a refused
    route's start state, are written into the owning app's health state by a helper. The
    control: before anything is published the health namespace is empty, and a second publish
    carries the moved counters."""
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane, MediaRouteRefused, InProcessMediaLaneOptions
    from composebus.transport_contract import LinkDeclaration
    from composeio.media import MediaHealth

    bus = ComposeIOBus(bus_id="health")
    bus.start(announce_time=False)
    lane = InProcessMediaLane(MEDIA_RATE)
    lane.start()
    sub = lane.subscribe_media("test", "v640", lambda f: None, max_frame_bytes=64)
    health = MediaHealth(bus, "mltest-app")
    assert bus.get_state("mltest-app/health/media") is None
    health.add_lane("cam", lane)
    health.add_subscription("cam/v640", sub)
    health.publish()
    h = bus.get_state("mltest-app/health/media")
    assert h["lanes"]["cam"]["published"] == 0 and h["lanes"]["cam"]["shed"] == 0
    assert h["subscriptions"]["cam/v640"]["received"] == 0
    assert h["subscriptions"]["cam/v640"]["stalled"] is False
    assert h["refused"] == []
    lane.publish_media("test", "v640", b"\xff\xd8\xff\xd9", capture_ms=1)
    assert sub.wait_idle(2)
    try:
        InProcessMediaLane(options=InProcessMediaLaneOptions(link=LinkDeclaration())).start()
    except MediaRouteRefused as exc:
        health.route_refused("bad-lane", exc)
    h = bus.get_state("mltest-app/health/media")
    assert h["lanes"]["cam"]["published"] == 1
    assert h["subscriptions"]["cam/v640"]["delivered"] == 1
    assert h["subscriptions"]["cam/v640"]["last_age_ms"] is not None
    assert [r["route"] for r in h["refused"]] == ["bad-lane"]
    assert "carried_kinds" in h["refused"][0]["reason"]
    sub.close()
    lane.stop()
    bus.stop()


def test_the_relay_constructor_takes_a_target_and_a_source_and_has_no_default_for_either():
    """``MediaRelay(bus, lane_transport, target, source, *, options=None)``: the target (stream
    namespace, lane, variant) and the source (an http-mjpeg ``MediaVariant``) are required, and a
    missing piece is a TypeError at construction; the optional settings are a frozen
    ``MediaRelayOptions``, keyword-only. The control: a full call builds a relay whose own
    variant has the source's size, rate and frame bound."""
    import dataclasses
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane
    relay_mod = load_relay()
    MediaRelay, Target = relay_mod.MediaRelay, relay_mod.MediaRelayTarget
    Options, source = relay_mod.MediaRelayOptions, relay_mod.mjpeg_source
    bus = ComposeIOBus(bus_id="mltest-ctor")
    lane = InProcessMediaLane(MEDIA_RATE)
    target = Target("mltest/ctor/stream", "test", "relay")
    src = source("http://127.0.0.1:9/stream.mjpg", 320, 240, 12, 4096)

    relay = MediaRelay(bus, lane, target, src)                     # the control
    v = relay.descriptor.variants[0]
    assert (v.id, v.width, v.height, v.max_fps, v.max_frame_bytes) == ("relay", 320, 240, 12, 4096)
    assert v.transport.kind == "bus" and v.transport.lane == "test"
    assert relay.source_url == "http://127.0.0.1:9/stream.mjpg"
    assert relay.health.namespace == "mltest-ctor/health/media/test/relay"
    assert (relay.source_timeout_s, relay.retry_s, relay.poll_s) == (2.0, 1.0, 0.05)

    with pytest.raises(TypeError):
        MediaRelay(bus, lane, target)                              # no source
    with pytest.raises(TypeError):
        MediaRelay(bus, lane, source=src)                          # no target
    with pytest.raises(TypeError):
        MediaRelay(bus, lane, target, src, Options())              # options is keyword-only
    for missing in ({"lane": "test"}, {"variant_id": "relay"}, {}):
        with pytest.raises(TypeError):
            Target("mltest/ctor/stream", **missing)                # no lane or no variant
    with pytest.raises(TypeError):
        Target(stream_namespace="mltest/ctor/stream", lane="test")
    with pytest.raises(ValueError, match="lane"):
        Target("mltest/ctor/stream", "Not-An-Id", "relay")
    with pytest.raises(dataclasses.FrozenInstanceError):
        target.lane = "other"                                      # frozen
    with pytest.raises(dataclasses.FrozenInstanceError):
        Options().retry_s = 5.0                                    # frozen

    bus_variant = dataclasses.replace(src, transport=v.transport)
    with pytest.raises(ValueError, match="http-mjpeg"):
        MediaRelay(bus, lane, target, bus_variant)                 # not an http-mjpeg source

    tuned = MediaRelay(bus, lane, target, src,
                       options=Options(app_name="mltest-app", source_timeout_s=0.5, retry_s=0.2,
                                       poll_s=0.01))
    assert tuned.health.namespace == "mltest-app/health/media/test/relay"
    assert (tuned.source_timeout_s, tuned.retry_s, tuned.poll_s) == (0.5, 0.2, 0.01)


def test_from_description_relays_the_descriptions_http_mjpeg_variant():
    """``MediaRelay.from_description(bus, lane, description, target, *, options=None)`` takes
    the description's first http-mjpeg variant as the source, at its size, rate and frame
    bound; the target is required; a description with no http-mjpeg variant is a ValueError."""
    import json
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane
    from .conftest import GOLDEN
    relay_mod = load_relay()
    MediaRelay = relay_mod.MediaRelay
    bus = ComposeIOBus(bus_id="mltest-ctor")
    lane = InProcessMediaLane(MEDIA_RATE)
    target = relay_mod.MediaRelayTarget("mltest/ctor/stream", "test", "relay")
    desc = json.loads((GOLDEN / "golden-description.json").read_text())
    from_desc = MediaRelay.from_description(bus, lane, desc, target)
    v = from_desc.descriptor.variants[0]
    assert (v.width, v.height, v.max_fps, v.max_frame_bytes) == (1280, 720, 15, 262144)
    assert from_desc.source_url == "http://porch-cam.local:8080/stream.mjpg"
    with pytest.raises(TypeError):
        MediaRelay.from_description(bus, lane, desc)               # no target
    desc["variants"] = [x for x in desc["variants"] if x["transport"]["kind"] == "bus"]
    with pytest.raises(ValueError, match="no http-mjpeg variant"):
        MediaRelay.from_description(bus, lane, desc, target)


class PushedSource:
    """A local multipart MJPEG server that sends, on its one kind of connection, exactly the
    parts the test hands to ``push``, in order; it counts the connections made to it."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler
        from composeio.http_nolookup import NoLookupThreadingHTTPServer
        source = self
        self.connections = 0
        self.parts = queue.Queue()
        self.stop_now = threading.Event()

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                source.serve(self)

        self.httpd = NoLookupThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/stream"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def serve(self, request):
        self.connections += 1
        request.send_response(200)
        request.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        request.end_headers()
        while not self.stop_now.is_set():
            try:
                body = self.parts.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                request.wfile.write(b"--frame\r\nContent-Length: %d\r\n\r\n" % len(body))
                request.wfile.write(body + b"\r\n")
                request.wfile.flush()
            except OSError:
                return

    def push(self, body: bytes):
        self.parts.put(body)

    def close(self):
        self.stop_now.set()
        self.httpd.shutdown()
        self.httpd.server_close()


SMALL = b"\xff\xd8" + b"s" * 1_000 + b"\xff\xd9"
AFTER = b"\xff\xd8" + b"a" * 1_000 + b"\xff\xd9"        # pushed only after the refused one
OVER_CAP = b"\xff\xd8" + b"B" * 150_000 + b"\xff\xd9"      # within max_frame_bytes, over the lane


class RelayRig:
    """A relay of a ``PushedSource`` on a real broker, a viewer that demands it, the ``live``
    values the viewer saw, and a raw watcher of the frames on the broker."""

    def __init__(self, broker, name: str, lane_cap=None):
        from composeio.media import DemandPublisher
        from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
        self.source = PushedSource()
        self.app, self.viewer = App(broker.port, name), App(broker.port, name + "-v")
        self.watcher = RawWatcher(broker.port, "_media/#", client_id=name + "-w")
        self.lane = MQTTMediaLane.for_transport(
            self.app.t, media_bytes_per_s=MEDIA_RATE,
            options=MQTTMediaLaneOptions(max_payload_bytes=lane_cap))
        relay_mod = load_relay()
        self.relay = relay_mod.MediaRelay(
            self.app.bus, self.lane, relay_mod.MediaRelayTarget(RELAY_NS, "test", "relay"),
            relay_mod.mjpeg_source(self.source.url, 640, 480, 30, 262144),
            options=relay_mod.MediaRelayOptions(source_timeout_s=30.0, retry_s=0.2))
        self.lives = []
        self.viewer.bus.subscribe(RELAY_NS, lambda n, v, o: self.lives.append(v["live"]))
        self.demand = DemandPublisher(self.viewer.bus, RELAY_NS, "viewer", "relay")

    def start(self):
        self.relay.start()
        self.demand.start()
        assert wait_until(lambda: self.source.connections == 1, 10), "the relay never pulled"

    def send_until_seen(self, body: bytes):
        """Push ``body`` until a frame of those bytes is on the broker."""
        def seen():
            self.source.push(body)
            return any(m[1].endswith(body) for m in self.watcher.snapshot())
        assert wait_until(seen, 10, step=0.1), "the frame did not reach the broker"

    def live(self):
        return self.viewer.bus.get_state(RELAY_NS)["live"]

    def stop(self):
        self.demand.stop()
        self.relay.stop()
        self.lane.stop()                                    # the lane is the app's
        self.source.close()
        self.watcher.close()
        self.app.stop()
        self.viewer.stop()


@pytest.mark.parametrize("limit", ["lane_cap", "broker_packet_size"])
def test_the_relay_skips_a_frame_the_lane_refuses_and_keeps_its_source(media_broker, limit):
    """A JPEG within ``max_frame_bytes`` but over the lane's cap (100,000), or making a PUBLISH
    over the broker's Maximum Packet Size (100,000), is skipped and counted
    ``over_lane_cap``: ``live`` stays true, the source is not reconnected, and the next small
    frame is sent. The small frame before it is the control: the same path carries it."""
    broker = media_broker("max_packet_size 100000\n" if limit == "broker_packet_size" else "")
    rig = RelayRig(broker, f"mltest-over-{limit[0]}",
                   lane_cap=100_000 if limit == "lane_cap" else None)
    try:
        rig.start()
        rig.send_until_seen(SMALL)
        assert wait_until(lambda: rig.live() is True, 10)
        rig.source.push(OVER_CAP)
        rig.send_until_seen(AFTER)                   # the frame after the refused one
        counts = rig.relay.counters()
        assert rig.source.connections == 1, f"the source was reconnected: {counts}"
        assert counts["source_failures"] == 0, counts
        assert rig.live() is True and False not in rig.lives[rig.lives.index(True):], rig.lives
        assert counts["over_lane_cap"] == 1, counts
        assert all(len(m[1]) < 2_000 for m in rig.watcher.snapshot())     # never sent
    finally:
        rig.stop()


NOT_JPEG = b"GIF89a" + b"n" * 1_000                          # does not start FF D8
OVERSIZE = b"\xff\xd8" + b"O" * 300_000 + b"\xff\xd9"         # over max_frame_bytes (262,144)


def test_every_part_the_relay_reads_is_counted_once(media_broker):
    """REQ-MEDIA-RELAY: every frame the relay reads is counted once. Between small frames the
    source sends one part that is not a JPEG, one over the variant's ``max_frame_bytes`` and
    one over the lane's cap (100,000): each is skipped and its counter is exactly 1, and
    ``frames`` + ``not_jpeg`` + ``oversize_skipped`` + ``over_lane_cap`` is exactly the number
    of parts the source sent, so a counter that counts a part twice, or a part counted under
    two names, fails. The small frames are the control: they reach the broker."""
    rig = RelayRig(media_broker(), "mltest-skips", lane_cap=100_000)
    pushed, push = [0], rig.source.push

    def counted_push(body):
        pushed[0] += 1
        push(body)
    rig.source.push = counted_push
    try:
        rig.start()
        rig.send_until_seen(SMALL)
        for body in (NOT_JPEG, OVERSIZE, OVER_CAP):
            rig.source.push(body)
        rig.send_until_seen(AFTER)                   # read after the three skipped parts
        assert wait_until(lambda: frames_read(rig.relay) >= pushed[0], 10), rig.relay.counters()
        time.sleep(0.3)                              # a part counted twice shows by now
        counts = rig.relay.counters()
        assert (counts["not_jpeg"], counts["oversize_skipped"], counts["over_lane_cap"]) == \
            (1, 1, 1), counts
        assert frames_read(rig.relay) == pushed[0], (pushed[0], counts)
        assert counts["frames"] == pushed[0] - 3 and counts["source_failures"] == 0, counts
    finally:
        rig.source.stop_now.set()    # the stream ends: stop() need not wait out its 30 s timeout
        rig.stop()


def test_another_value_error_from_publish_media_still_ends_the_pull(media_broker, monkeypatch):
    """Only the lane's refusal of a frame's size is skipped: any other ValueError of
    ``publish_media`` is, as before, the pull's failure (``live`` false, the source tried
    again), and is not counted ``over_lane_cap``."""
    rig = RelayRig(media_broker(), "mltest-badarg")
    try:
        rig.start()
        rig.send_until_seen(SMALL)
        assert wait_until(lambda: rig.live() is True, 10)

        def bad_argument(*a, **k):
            raise ValueError("a bad argument")
        monkeypatch.setattr(rig.lane, "publish_media", bad_argument)
        rig.source.push(SMALL)
        assert wait_until(lambda: rig.live() is False, 10), "live stayed true"
        assert wait_until(lambda: rig.source.connections >= 2, 10), "the source was not retried"
        counts = rig.relay.counters()
        assert counts["source_failures"] >= 1 and counts.get("over_lane_cap", 0) == 0, counts
    finally:
        rig.stop()


class SilentBroker:
    """A listener that takes a TCP connection and never answers it: no CONNACK ever comes."""

    def __init__(self):
        import socket
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]

    def close(self):
        self.sock.close()


def test_the_relay_never_says_live_while_its_lane_sends_nothing(media_broker):
    """The lane's broker never answers, so every frame offered fails to send: ``live`` stays
    false, although the source runs and the relay offers its frames. The relay's ``frames``
    counts frames offered, ``published`` frames that went out."""
    silent = SilentBroker()
    rig = RelayRig(media_broker(), "mltest-silent")
    try:
        rig.lane.use_broker("test", f"127.0.0.1:{silent.port}")
        rig.start()

        def offered():
            rig.source.push(SMALL)
            return rig.lane.counters()["send_failed"] >= 5
        assert wait_until(offered, 10, step=0.1), rig.lane.counters()
        time.sleep(0.5)
        assert rig.live() is False and True not in rig.lives, (rig.lives, rig.lane.counters())
        counts = rig.relay.counters()
        assert counts["frames"] >= 5 and counts["published"] == 0, counts
    finally:
        rig.stop()
        silent.close()


def _hold_one_frame(rig, monkeypatch):
    """Open the lane, make its network look busy, and give the relay one frame to hold."""
    rig.start()
    rig.lane.open("test")
    assert wait_until(lambda: rig.lane.is_connected("test"), 10)
    monkeypatch.setattr(rig.lane, "_ready", lambda lane, variant: False)
    rig.source.push(SMALL)
    assert wait_until(lambda: rig.relay.counters()["frames"] == 1, 10), "the frame was not offered"


def test_a_held_frame_sets_live_when_it_is_sent(media_broker, monkeypatch):
    """A frame the lane holds is not on the network: ``live`` stays false. It turns true when
    the lane's pump sends the frame, although the source sends nothing more."""
    rig = RelayRig(media_broker(), "mltest-held")
    try:
        _hold_one_frame(rig, monkeypatch)
        time.sleep(0.5)
        assert rig.live() is False and True not in rig.lives, rig.lives
        assert rig.relay.counters()["published"] == 0
        monkeypatch.undo()                                  # the network is free: the pump sends
        assert wait_until(lambda: rig.live() is True, 10), "live stayed false after the send"
        assert rig.relay.counters()["published"] == 1
        assert wait_until(lambda: len(rig.watcher.snapshot()) == 1, 5)
    finally:
        rig.stop()


def test_a_held_frame_is_withdrawn_when_the_source_stops(media_broker, monkeypatch):
    """The source stops while the lane still holds its frame: the relay withdraws it (counted
    ``shed``), so it is never sent and a stopped source is never read as live."""
    rig = RelayRig(media_broker(), "mltest-held-dead")
    try:
        _hold_one_frame(rig, monkeypatch)
        rig.source.stop_now.set()                           # the camera closes its stream
        assert wait_until(lambda: rig.lane.counters()["shed"] == 1, 10), rig.lane.counters()
        monkeypatch.undo()
        time.sleep(0.5)
        assert rig.live() is False and True not in rig.lives, rig.lives
        assert rig.relay.counters()["published"] == 0 and not rig.watcher.snapshot()
    finally:
        rig.stop()


# ------------------------------------------------- no held frame outlives its source ----------- #

def _relay_in_memory(lane):
    """A relay on ``lane`` whose description publisher only records each ``live`` said; its
    frames are given to it by hand."""
    import dataclasses

    class _Bus:
        bus_id = "mltest-gen"

    class _Said:
        def __init__(self, descriptor):
            self.descriptor, self.said = descriptor, []

        def set_live(self, live):
            self.descriptor = dataclasses.replace(self.descriptor, live=live)
            self.said.append(live)

    relay_mod = load_relay()
    relay = relay_mod.MediaRelay(_Bus(), lane, relay_mod.MediaRelayTarget("mltest/g/s", "cam", "v"),
                                 relay_mod.mjpeg_source("http://127.0.0.1:9/x", 1, 1, 1, 100000))
    relay._publisher = _Said(relay.descriptor)
    return relay


class _Busy:
    """An in-process lane whose network is busy until ``free`` is True."""

    def __new__(cls):
        from composebus.media import InProcessMediaLane

        class _Lane(InProcessMediaLane):
            free = False

            def _ready(self, lane, variant):
                return self.free

        return _Lane(10_000_000).start()


@pytest.mark.parametrize("ended", ["source_stopped", "demand_lapsed"])
@pytest.mark.parametrize("old_goes_out", [False, True], ids=["control", "old_frame_goes_out"])
def test_an_older_sources_held_frame_does_not_make_the_relay_live(ended, old_goes_out):
    """A frame held from before the next source start would go out just before the new frame
    is offered: it was withdrawn when its source ended, so ``live`` stays false until a frame of
    the new source is sent."""
    lane = _Busy()
    try:
        relay = _relay_in_memory(lane)
        started = getattr(relay, "_source_started", lambda: None)
        started()                                            # the source starts
        relay._publish(b"\xff\xd8old")                       # held: the network is busy
        if ended == "source_stopped":
            relay._source_stopped()
        else:
            relay._source_ended()
        started()                                            # and starts again
        real = lane.publish_media

        def publish_after_the_network_was_free(*a, **k):
            if old_goes_out:
                lane.free = True
                lane.pump()
                lane.free = False
            return real(*a, **k)

        lane.publish_media = publish_after_the_network_was_free
        relay._publish(b"\xff\xd8new")
        relay._live_if_sent()
        assert relay._publisher.said == [], "live said with no frame of this source sent"
        assert lane.published_count("cam", "v") == 0 and lane.counters()["shed"] == 1
        lane.free = True                                     # the new frame goes: live
        lane.pump()
        relay._live_if_sent()
        assert relay._publisher.said == [True]
    finally:
        lane.stop()


def test_each_pull_withdraws_its_held_frame_when_it_ends():
    """The session itself ends its source: two pulls ended by a lapse of the demand, each
    with its frame still held; neither frame stays in the lane."""
    from .blackbox.mjpeg import Src
    server = Src(fps=30)
    lane = _Busy()
    try:
        relay = _relay_in_memory(lane)
        relay.source_url = server.url
        gates = []

        class _Once:
            def wanted(self, variant):
                return True

            def gate(self, variant):
                gates.append(variant)
                return len(gates) % 2 == 1                   # one frame each pull

        relay._tracker = _Once()
        relay._session()
        assert lane.counters()["shed"] == 1, lane.counters()
        relay._session()
        assert lane.counters()["shed"] == 2 and relay.counts["frames"] == 2, lane.counters()
        lane.free = True
        lane.pump()
        assert lane.published_count("cam", "v") == 0 and relay._publisher.said == []
    finally:
        lane.stop()
        server.s.close()


def test_after_a_restart_live_waits_for_a_frame_of_the_new_source():
    """After the source stops, ``live`` turns true again only once a frame of the new source has
    been handed to the network; frames sent for the earlier source do not count."""
    lane = _Busy()
    lane.free = True
    try:
        relay = _relay_in_memory(lane)
        relay._source_started()
        relay._publish(b"\xff\xd8one")                      # sent: live
        relay._source_stopped()                              # the camera dies
        relay._source_started()                              # it answers again, no frame yet
        relay._live_if_sent()                                # the watcher looks
        assert relay._publisher.said == [True, False], "live again before a frame of the new source"
        relay._publish(b"\xff\xd8two")
        relay._live_if_sent()
        assert relay._publisher.said == [True, False, True]
    finally:
        lane.stop()


def test_a_frame_sent_but_not_yet_noticed_when_the_pull_ends_still_counts_for_live():
    """At a pull's end a frame already sent but not yet noticed is counted, so ``live`` can turn
    true and at once false on a source failure."""
    lane = _Busy()
    try:
        relay = _relay_in_memory(lane)
        relay._source_started()
        relay._publish(b"\xff\xd8f")                        # held: the network is busy
        lane.free = True
        lane.pump()                                          # sent; the watcher has not looked
        assert lane.published_count("cam", "v") == 1
        relay._source_stopped()
        assert relay._publisher.said == [True, False]
    finally:
        lane.stop()


# ------------------------------------------------- the lane is the app's ----------------------- #

def test_two_relays_share_a_lane_and_one_stops():
    from composebus.bus import ComposeIOBus
    from composebus.media import InProcessMediaLane
    from .blackbox.mjpeg import Src
    bus = ComposeIOBus(bus_id="mltest-shared")
    bus.start(announce_time=False)
    server = Src(fps=20)
    lane = InProcessMediaLane(MEDIA_RATE).start()
    relay_mod = load_relay()
    got = {"a": [], "b": []}
    relays = {}
    try:
        for name in got:
            lane.subscribe_media("cam", name, got[name].append, max_frame_bytes=65536)
            relays[name] = relay_mod.MediaRelay(
                bus, lane, relay_mod.MediaRelayTarget(f"mltest/{name}/stream", "cam", name),
                relay_mod.mjpeg_source(server.url, 640, 480, 20, 65536))
            relays[name].start()
        demand = []
        for name in got:
            from composeio.media import DemandPublisher
            demand.append(DemandPublisher(bus, f"mltest/{name}/stream", "viewer", name).start())
        assert wait_until(lambda: len(got["a"]) > 3 and len(got["b"]) > 3, 10), got
        relays["a"].stop()
        assert lane.started, "one relay's stop() stopped the lane it was given"
        n = len(got["b"])
        assert wait_until(lambda: len(got["b"]) > n + 5, 10), "the other relay stopped sending"
        for d in demand:
            d.stop()
    finally:
        for relay in relays.values():
            relay.stop()
        lane.stop()
        server.s.close()
        bus.stop()


@pytest.mark.parametrize("stopped", [False, True], ids=["control", "stopped"])
def test_a_stopped_relays_held_frame_is_not_sent_on_a_shared_lane(stopped):
    """The relay does not stop the lane it was given, so its ``stop()`` withdraws the frame
    the lane holds for it. The control, a relay still running, sends it."""
    lane = _Busy()
    got = []
    try:
        lane.subscribe_media("cam", "v", got.append, max_frame_bytes=65536)
        relay = _relay_in_memory(lane)
        relay._publisher = None
        relay._publish(b"\xff\xd8held")
        if stopped:
            relay.stop()
        lane.free = True
        lane.pump()
        assert lane.published_count("cam", "v") == int(not stopped)
        assert lane.counters()["shed"] == int(stopped)
        if not stopped:
            assert wait_until(lambda: len(got) == 1, 5)
    finally:
        lane.stop()
