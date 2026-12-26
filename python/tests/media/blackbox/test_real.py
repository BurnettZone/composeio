import json, time, threading, subprocess, sys, os, http.server, socketserver, importlib.util, socket
import pytest
from .support import *
from composebus.media import *
from composeio.media import *
from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions

NS = "mlqa/camera/feed/porch/stream"
def mk(broker, cid, rate=2e6, **kw):
    return MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=rate,
                         options=MQTTMediaLaneOptions(client_id=cid, **kw))

def _marked_written(info) -> bool:
    """paho's own mark that it wrote this publish to the socket (a failed publish waits on
    nothing)."""
    try:
        return bool(info.is_published())
    except (RuntimeError, ValueError):
        return True

def test_two_connections_qos_retain_and_control_clean(broker, apps):
    """Frames go on the lane's own connection, QoS 0, not retained. Each frame is offered once
    the one before it has ARRIVED at the watcher and paho has marked it written: the lane must
    then send it at once (publish_media True), on any machine. paho sets that mark on its own
    thread just after the bytes leave, so the test waits for it (bounded) rather than for a
    fixed time, and reads it from what paho's publish() returned, not from the lane's record
    of what it waits on, so a lane that records the wrong object is judged too. Offered on a
    timer instead, a machine whose network writes late has the lane hold and shed, as
    specified, and fewer than 5 arrive."""
    a = apps("ctlA"); w = Watch(broker.port)
    lane = mk(broker, "ctlA").start()
    try:
        lane.open("camera")
        assert wait_for(lambda: lane.is_connected("camera"))
        a.bus.ensure_namespace("mlqa/v", engine_config="json") if hasattr(a.bus, "ensure_namespace") else None
        arrived = lambda: sum(m[1] == "_media/camera/v640" for m in w.msgs)
        paho, handed = lane._clients[("camera", "pub")].client, []
        publish = paho.publish
        paho.publish = lambda *args, **kw: handed.append(publish(*args, **kw)) or handed[-1]
        for i in range(5):
            assert wait_for(lambda i=i: arrived() == i), f"frame {i - 1} never arrived: {lane.counters()}"
            assert i == 0 or wait_for(lambda i=i: _marked_written(handed[i - 1])), \
                f"paho never marked frame {i - 1} written although it arrived: {lane.counters()}"
            assert lane.publish_media("camera", "v640", b"\xff\xd8" + bytes(30000), capture_ms=1) is True, \
                f"frame {i} was held although paho had written the one before it: {lane.counters()}"
        assert wait_for(lambda: arrived() == 5)
        assert all(m[3] == 0 and not m[4] for m in w.msgs if m[1].startswith("_media/"))
        log = broker.text()
        assert re.search(r"as ctlA-media-camera-pub-[0-9a-f]{6} ", log) and "as ctlA " in log
        assert not [l for l in log.splitlines() if re.match(r"^\d+: ctlA \d+ .*_media", l)]
        assert not [l for l in log.splitlines() if "Received PUBLISH from ctlA " in l and "_media" in l]
    finally:
        lane.stop(); w.stop()

def test_connect_failures_and_no_replay(broker):
    pub, sub = mk(broker, "p").start(), mk(broker, "s", reconnect_min_delay_s=0.2, reconnect_max_delay_s=0.5).start()
    pub.reconnect_min_delay_s = 0.2; pub.reconnect_max_delay_s = 0.5
    got = []; sub.subscribe_media("camera", "v640", lambda f: got.append(f.data), max_frame_bytes=100)
    pub.open("camera"); assert wait_for(lambda: pub.is_connected("camera") and sub.is_connected("camera"))
    time.sleep(0.3)
    broker.stop(); assert wait_for(lambda: not pub.is_connected("camera"))
    r = [pub.publish_media("camera", "v640", b"DOWN%d" % i, capture_ms=1) for i in range(20)]
    time.sleep(3)
    c = pub.counters(); print("DOWN", c)
    broker.start(); assert wait_for(lambda: pub.is_connected("camera") and sub.is_connected("camera"), 20)
    time.sleep(0.5); pub.publish_media("camera", "v640", b"AFTER", capture_ms=1)
    assert wait_for(lambda: b"AFTER" in got)
    assert not any(g.startswith(b"DOWN") for g in got) and not any(r)
    assert c["lanes"]["camera"]["connect_failures"] > 0
    pub.stop(); sub.stop()

def test_default_client_id_two_apps_same_lane(broker):
    """a producer and a subscriber built with the default client_id on one broker"""
    a = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=2e6).start()
    b = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=2e6).start()
    got = []; a.subscribe_media("camera", "v640", got.append, max_frame_bytes=100)
    b.open("camera")
    n = 0; t = time.monotonic()
    while time.monotonic() - t < 6: b.publish_media("camera", "v640", b"x", capture_ms=1); n += 1; time.sleep(0.05)
    print("COLLIDE offered", n, "got", len(got), "takeovers", broker.text().count("already connected"), a.counters()["lanes"])
    a.stop(); b.stop(); assert len(got) > 0.9 * n

def test_demand_over_broker_expiry_and_refresh(broker, apps):
    prod, a, b, c = apps("prod"), apps("suba"), apps("subb"), apps("subc")
    tr = DemandTracker(prod.bus, NS, desc(variant("v640"), variant("v360", 360, 360)))
    pa = DemandPublisher(a.bus, NS, "a", "v640").start()
    pb = DemandPublisher(b.bus, NS, "b", "v640").start()
    c.bus.register_namespace(NS + "/demand/c", "json", scope=__import__("composebus.namespace").namespace.Scope.GLOBAL)
    c.bus.publish_state(NS + "/demand/c", {"variant": "v360", "until": 1.0})
    # an ESP32 with no clock: the same value every 5 s
    e = apps("esp"); _d = __import__("composeio.media", fromlist=["x"])._declare
    _d(e.bus, NS + "/demand/esp", 5.0)
    stop = threading.Event()
    def esp():
        while not stop.wait(5) or False: e.bus.publish_state(NS + "/demand/esp", {"variant": "v360", "until": 0})
    e.bus.publish_state(NS + "/demand/esp", {"variant": "v360", "until": 0})
    th = threading.Thread(target=esp, daemon=True); th.start()
    assert wait_for(lambda: tr.wanted("v640") and tr.wanted("v360"))
    r = retained(broker.port); keys = sorted(k.rsplit("/", 1)[1] for k in r if "/demand/" in k)
    exps = {k.rsplit("/", 1)[1]: r[k][5] for k in r if "/demand/" in k}
    print("BEFORE", keys, exps)
    time.sleep(8); pa.stop(); time.sleep(16.5)
    r = retained(broker.port); left = sorted(k.rsplit("/", 1)[1] for k in r if "/demand/" in k)
    print("AFTER", left)
    assert "a" not in left and {"b", "c", "esp"} <= set(left)
    assert tr.wanted("v640") and tr.wanted("v360"), "unchanged-value record must keep demand"
    pb.stop(); stop.set(); time.sleep(16.5)
    assert not tr.wanted("v640") and not tr.wanted("v360") and tr.ignored_demand == 0
    left = sorted(k.rsplit("/", 1)[1] for k in retained(broker.port) if "/demand/" in k); print("END", left)
    assert left == ["c"]

def test_declare_workaround_keeps_other_intervals(broker, apps):
    a = apps("k")
    from composebus.namespace import Scope
    a.bus.register_namespace("mlqa/early", "json", scope=Scope.GLOBAL, refresh_interval=2.0)
    a.t.declare_refresh_intervals({"mlqa/early": 2.0})
    ps = [DemandPublisher(a.bus, NS, f"s{i}", "v640") for i in range(50)]
    DemandPublisher(a.bus, NS, "s0", "v640")
    m = a.t._refresh_intervals
    print("INTERVALS", len(m), m.get("mlqa/early"), len(a.bus.namespaces))
    assert m["mlqa/early"] == 2.0 and m[NS + "/demand/s0"] == 5.0

def test_periodic_publication_and_live_change(broker, apps):
    a = apps("pp"); w = Watch(broker.port)
    p = DescriptionPublisher(a.bus, NS, desc())
    with pytest.raises(MediaDescriptorError): publish_description(a.bus, NS + "x", desc(variant(kind="ftp", url="ftp://h/")))
    p.start(); time.sleep(12); p.set_live(False); time.sleep(0.5); p.stop()
    ms = [m for m in w.msgs if m[1].endswith(NS)]
    t0 = ms[0][0]; times = [round(m[0] - t0, 1) for m in ms]; print("PUBS", times, [m[5] for m in ms])
    assert not [m for m in w.msgs if m[1].endswith("x")]
    assert len(ms) == 4 and all(m[5] == 15 for m in ms)
    w.stop()
