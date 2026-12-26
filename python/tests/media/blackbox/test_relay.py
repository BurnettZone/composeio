import json, time, threading, importlib.util, subprocess, sys, os
import pytest
from .support import *
from .mjpeg import Src
from composebus.media import *
from composeio.media import *
from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
spec = importlib.util.spec_from_file_location("blackbox_relay", TREE / "compose_projects/media_relay/relay.py")
relay_mod = importlib.util.module_from_spec(spec); sys.modules[spec.name] = relay_mod   # dataclasses need it
spec.loader.exec_module(relay_mod)
NS = "mlqa/relay/stream"

def setup(broker, apps, src, **kw):
    a = apps("relayctl"); lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6,
                                               options=MQTTMediaLaneOptions(client_id="relayctl"))
    r = relay_mod.MediaRelay(a.bus, lane, relay_mod.MediaRelayTarget(NS, "relay", "relay"),
                             relay_mod.mjpeg_source(src.url, 640, 480, 30, 65536), **kw).start()
    return r, a

def viewer(broker, apps, got):
    s = apps("viewer"); lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6,
                                             options=MQTTMediaLaneOptions(client_id="viewer")).start()
    sub = lane.subscribe_media("relay", "relay", lambda f: got.append(f.data), max_frame_bytes=65536)
    wait_for(lambda: lane.is_connected("relay"))
    return s, lane, sub

def _read(r):
    """every frame the relay read: offered to its lane, or skipped and counted"""
    c = r.counters(); return c["frames"] + c["not_jpeg"] + c["oversize_skipped"] + c["over_lane_cap"]

def test_rate_bytes_and_no_demand(broker, apps):
    """No demand, no pull. With demand: the relay READS at the source's rate (its own work on a
    local stream, so within 10 per cent on any machine); the network leg is judged by account,
    never by a rate: every frame read is published, shed or failed (none, the lane is up first),
    and every frame published reaches the viewer once, in order, with the source's bytes."""
    src = Src(); w = Watch(broker.port); r, a = setup(broker, apps, src); lane = None
    try:
        time.sleep(5)
        assert src.conns == 0 and not [m for m in w.msgs if m[1].startswith("_media")]
        got = []; s, lane, sub = viewer(broker, apps, got)
        r.lane_transport.open("relay"); assert wait_for(lambda: r.lane_transport.is_connected("relay"))
        d = DemandPublisher(s.bus, NS, "v", "relay").start()
        assert wait_for(lambda: src.sent > 0)
        t0, n0, s0 = time.monotonic(), _read(r), src.sent
        time.sleep(20)
        dt = time.monotonic() - t0; rx = _read(r) - n0; sx = src.sent - s0
        print("RATE source %.2f relay read %.2f ratio %.3f" % (sx/dt, rx/dt, rx/sx), r.counters())
        assert abs(rx - sx) <= 0.1 * sx, f"the relay read {rx} of the {sx} frames its source sent in 20 s"
        d.stop(); t = time.monotonic()
        assert wait_for(lambda: src.open == 0, 20); print("CLOSED after", round(time.monotonic()-t,1), "s; skipped", r._tracker.skipped_no_demand)
        r.lane_transport.discard_held("relay", "relay")      # the pull is over: a held frame is shed
        c, lc = r.counters(), r.lane_transport.counters()
        assert c["frames"] == lc["published"] + lc["shed"] + lc["send_failed"] and lc["send_failed"] == 0, (c, lc)
        assert wait_for(lambda: sub.counters()["received"] >= c["published"], 10); sub.wait_idle()
        sc = sub.counters(); print("ACCOUNT", c, lc, sc)
        assert sc["received"] == c["published"] and sc["delivered"] + sc["superseded"] == sc["received"], (sc, c)
        sent = set(src.frames); idx = [src.frames.index(g) for g in got]
        assert got and all(g in sent for g in got) and idx == sorted(set(idx))
    finally:
        r.stop(); r.lane_transport.stop(); w.stop()
        if lane is not None: lane.stop()

@pytest.mark.parametrize("mode", ["close", "silent"])
def test_source_stops_and_recovers(broker, apps, mode):
    src = Src(); r, a = setup(broker, apps, src)
    got = []; s, lane, sub = viewer(broker, apps, got)
    live = []; s.bus.subscribe(NS, lambda new, old=None: live.append(new and new.get("live"))) 
    d = DemandPublisher(s.bus, NS, "v", "relay").start()
    assert wait_for(lambda: len(got) > 30) and r._publisher.descriptor.live
    time.sleep(3); assert r._publisher.descriptor.live
    src.mode = mode; t = time.monotonic()
    assert wait_for(lambda: not r._publisher.descriptor.live, 8); print("LIVEFALSE", mode, round(time.monotonic()-t,2))
    assert wait_for(lambda: sub.stalled, 5); n = len(got); time.sleep(1); assert len(got) == n
    # a viewer that obeys live=false stops watching; the camera then returns
    d.stop(); time.sleep(17); src.mode = "run"; time.sleep(8)
    print("RECOVER live after camera returned with no demand:", r._publisher.descriptor.live)
    r.stop(); r.lane_transport.stop(); lane.stop()

def test_no_content_length_and_health(broker, apps):
    src = Src(length=False); r, a = setup(broker, apps, src)
    got = []; s, lane, sub = viewer(broker, apps, got)
    d = DemandPublisher(s.bus, NS, "v", "relay").start()
    assert wait_for(lambda: len(got) > 20)
    assert all(g in set(src.frames) for g in got)
    time.sleep(6)
    ret = retained(broker.port); h = [k for k in ret if "health/media" in k]
    print("HEALTH topics while library relay runs:", h, "snapshot keys", list(r.health.snapshot()))
    d.stop(); r.stop(); r.lane_transport.stop(); lane.stop()

def test_two_cli_relays(broker, apps):
    """two relays (two streams) run by the CLI on one broker"""
    src = Src()
    env = dict(os.environ)
    procs = [subprocess.Popen([sys.executable, str(TREE / "compose_projects/media_relay/relay.py"), "--url", src.url,
             "--namespace", f"mlqa/r{i}/stream", "--bus", f"mqtt://127.0.0.1:{broker.port}", "--media-bytes-per-s", "5000000",
             "--lane", "relay", "--variant", f"v{i}"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) for i in (1, 2)]
    try:
        v = apps("viewer2"); lane = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=5e6,
                                                  options=MQTTMediaLaneOptions(client_id="viewer2")).start()
        n = [0, 0]; subs = [lane.subscribe_media("relay", f"v{i}", lambda f, i=i: n.__setitem__(i-1, n[i-1]+1), max_frame_bytes=65536) for i in (1, 2)]
        time.sleep(3)
        ds = [DemandPublisher(v.bus, f"mlqa/r{i}/stream", "v", f"v{i}").start() for i in (1, 2)]
        time.sleep(5); n0 = list(n); time.sleep(10)
        rate = [(n[i] - n0[i]) / 10 for i in (0, 1)]
        ids = re.findall(r"New client connected from \S+ as (\S+) \(", broker.text())
        print("TWO-RELAY fps", rate, "relay lane connects", ids.count("media-relay-media-relay"), sorted(set(ids)))
        lane.stop()
    finally:
        for p in procs: p.terminate()
        for p in procs:
            err = p.communicate(timeout=20)[1]
            print("ERRLINES", err.count("lost its connection"))
