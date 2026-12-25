import socket, threading, time, statistics
from .support import *
from composebus.media import *
from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
from composebus.namespace import Scope

class Proxy:
    """each TCP connection gets its own upstream rate"""
    def __init__(self, to, rate):
        self.to, self.rate = to, rate
        self.s = socket.socket(); self.s.bind(("127.0.0.1", 0)); self.s.listen(8); self.port = self.s.getsockname()[1]
        threading.Thread(target=self.acc, daemon=True).start()
    def acc(self):
        while True:
            c, _ = self.s.accept(); c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            u = socket.create_connection(("127.0.0.1", self.to))
            threading.Thread(target=self.pipe, args=(c, u, self.rate), daemon=True).start()
            threading.Thread(target=self.pipe, args=(u, c, None), daemon=True).start()
    def pipe(self, a, b, rate):
        nxt = time.monotonic()
        try:
            while True:
                d = a.recv(4096)
                if not d: break
                if rate:
                    nxt = max(nxt, time.monotonic()) + len(d) / rate
                    time.sleep(max(0, nxt - time.monotonic()))
                b.sendall(d)
        except OSError: pass

def p95(x): return sorted(x)[int(0.95 * len(x)) - 1]

def rtts(a, b, seen, n=40):
    out = []
    for i in range(n):
        k = f"{time.monotonic()}-{i}"; ev = seen[k] = threading.Event(); t = time.monotonic()
        a.bus.publish_state("mlqa/lat", {"k": k}); ev.wait(10); out.append((time.monotonic() - t) * 1000); time.sleep(0.02)
    return out

def test_control_latency_over_slow_uplink(broker, apps):
    px = Proxy(broker.port, 800_000)
    from composeio.bus import ComposeIOBus
    a = App(px.port, "lat-a"); b = apps("lat-b"); seen = {}
    for x in (a, b): x.bus.register_namespace("mlqa/lat", "json", scope=Scope.GLOBAL)
    b.bus.subscribe_pattern("mlqa/*", lambda n, v, *r: v and v.get("k") in seen and seen[v["k"]].set())
    time.sleep(0.5)
    base = p95(rtts(a, b, seen))
    lane = MQTTMediaLane("127.0.0.1", px.port, media_bytes_per_s=1048576,
                         options=MQTTMediaLaneOptions(client_id="lat-a")).start(); lane.open("camera")
    assert wait_for(lambda: lane.is_connected("camera"))
    frame = b"\xff\xd8" + bytes(32766)
    def stream(send, stop):
        t = time.monotonic(); i = 0
        while not stop.is_set():
            send(); i += 1; time.sleep(max(0, t + i / 30 - time.monotonic()))
    out = {}
    for name, send in (("lane", lambda: lane.publish_media("camera", "v640", frame, capture_ms=1)),
                       ("control-socket", lambda: a.t.send_foreign("mlqa-raw/v640", frame, qos=0))):
        stop = threading.Event(); th = threading.Thread(target=stream, args=(send, stop), daemon=True); th.start()
        time.sleep(1); out[name] = p95(rtts(a, b, seen)); print("PHASE", name, out[name], flush=True); stop.set(); th.join(); time.sleep(3)
    bound = max(2 * base, base + 50)
    print("LAT p95 base %.1f lane %.1f controlsock %.1f bound %.1f" % (base, out["lane"], out["control-socket"], bound), lane.counters()["shed"])
    lane.stop(); a.stop()
    assert out["lane"] <= bound

def test_link_slower_than_budget(broker):
    """uplink 250 kB/s, declared budget 2 MB/s, 30 fps x 32 kB: what age arrives?"""
    px = Proxy(broker.port, 250_000)
    pub = MQTTMediaLane("127.0.0.1", px.port, media_bytes_per_s=2e6,
                        options=MQTTMediaLaneOptions(client_id="sp")).start()
    sub = MQTTMediaLane("127.0.0.1", broker.port, media_bytes_per_s=2e6,
                        options=MQTTMediaLaneOptions(client_id="ss")).start()
    ages = []; sub.subscribe_media("camera", "v640", lambda f: ages.append(f.age_ms), max_frame_bytes=40000)
    pub.open("camera"); assert wait_for(lambda: pub.is_connected("camera") and sub.is_connected("camera"))
    t = time.monotonic()
    for i in range(300):
        pub.publish_media("camera", "v640", b"x" * 32768, capture_ms=int(time.time() * 1000))
        time.sleep(max(0, t + (i + 1) / 30 - time.monotonic()))
    c = pub._clients[("camera", "pub")].client
    print("QUEUE ages_ms first", ages[:3], "last", ages[-3:], "queued packets", len(c._out_packet), pub.counters()["published"], pub.counters()["shed"])
    pub.stop(); sub.stop()
