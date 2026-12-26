import os, re, shutil, socket, struct, subprocess, sys, threading, time, json, math
from pathlib import Path
import pytest
os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"
TREE = Path(__file__).resolve().parents[4]
SPEC = TREE / "corpora/platform-specs/108-composebus-media-lane.lts"

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

class Broker:
    def __init__(self, d):
        # mosquitto as the repository's other real-broker tests find it: on PATH (Homebrew's sbin
        # on macOS, /usr/sbin from apt on the Linux CI job); without it the row is a named skip
        self.exe = shutil.which("mosquitto")
        if self.exe is None:
            pytest.skip("no `mosquitto` on PATH: the black-box real-broker rows of spec 108 were NOT run")
        self.port = free_port()
        self.log = d / "mosq.log"
        conf = d / "mosq.conf"
        conf.write_text(f"listener {self.port} 127.0.0.1\nallow_anonymous true\npersistence false\n"
                        f"log_dest file {self.log}\nlog_type all\n")
        self.conf = conf
        self.start()
    def start(self):
        self.proc = subprocess.Popen([self.exe, "-c", str(self.conf)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close(); return
            except OSError: time.sleep(0.05)
        raise RuntimeError("mosquitto did not start")
    def stop(self):
        self.proc.terminate(); self.proc.wait(10)
    def text(self):
        return self.log.read_text(errors="replace")

@pytest.fixture
def broker(tmp_path):
    b = Broker(tmp_path)
    yield b
    b.stop()

class Watch:
    """raw MQTT5 '#' subscriber"""
    def __init__(self, port, filt="#"):
        import paho.mqtt.client as mqtt
        self.msgs = []; self.ready = threading.Event()
        from composeio.paho_compat import new_paho_client   # the repo's one paho constructor
        self.c = new_paho_client(mqtt=mqtt, client_id=f"bb-watch-{free_port()}", protocol=mqtt.MQTTv5)
        self.c.on_connect = lambda c, *a: c.subscribe(filt, qos=1)
        self.c.on_subscribe = lambda *a: self.ready.set()
        self.c.on_message = lambda c, u, m: self.msgs.append(
            (time.monotonic(), m.topic, bytes(m.payload), m.qos, m.retain,
             getattr(m.properties, "MessageExpiryInterval", None)))
        self.c.connect("127.0.0.1", port); self.c.loop_start()
        assert self.ready.wait(10)
    def stop(self):
        self.c.loop_stop(); self.c.disconnect()

def retained(port, filt="#", wait=1.0):
    w = Watch(port, filt); time.sleep(wait); w.stop()
    return {m[1]: m for m in w.msgs if m[4]}

class App:
    def __init__(self, port, cid, start=True):
        from composeio.bus import ComposeIOBus
        from composeio.transport_mqtt import MQTTTransport
        self.t = MQTTTransport(broker="127.0.0.1", port=port, client_id=cid)
        self.bus = ComposeIOBus(bus_id=cid, global_transport=self.t)
        if start: self.start()
    def start(self):
        self.bus.start(announce_time=False)
        assert wait_for(lambda: self.t.is_connected, 10)
    def stop(self):
        try: self.bus.stop()
        finally: self.t.stop()

@pytest.fixture
def apps(broker):
    made = []
    def f(cid, **kw):
        a = App(broker.port, cid, **kw); made.append(a); return a
    yield f
    for a in made:
        try: a.stop()
        except Exception: pass

def wait_for(pred, timeout=15.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred(): return True
        time.sleep(step)
    return pred()

# ---- independent wire decoder, from the spec table only ----
def reference_decode(buf):
    if len(buf) < 28: return None
    if buf[0:4] != bytes([0x43, 0x4D, 0x45, 0x44]): return None
    ver = struct.unpack_from("<B", buf, 4)[0]; hl = struct.unpack_from("<B", buf, 5)[0]
    if ver != 1 or hl < 28 or hl > len(buf) or hl == len(buf): return None
    return dict(sequence=struct.unpack_from("<I", buf, 6)[0], capture_ms=struct.unpack_from("<Q", buf, 10)[0],
                present_at_ms=struct.unpack_from("<Q", buf, 18)[0], flags=struct.unpack_from("<H", buf, 26)[0],
                data=buf[hl:])

def lib_frame(seq, data=b"\xff\xd8\xff\xd9", cap=1798148400000, pres=0):
    return struct.pack("<4sBBIQQH", b"CMED", 1, 28, seq, cap, pres, 0) + data

def variant(i="v640", w=640, h=480, fps=30, kind="bus", **t):
    # max_frame_bytes is 65536 in every variant (no caller ever set another: its parameter is gone)
    tr = {"kind": kind}; tr.update(t or ({"lane": "camera"} if kind == "bus" else {"url": "http://h/x"}))
    return {"id": i, "codec": "jpeg", "width": w, "height": h, "max_fps": fps, "max_frame_bytes": 65536, "transport": tr}

def desc(*v, live=True):
    return {"schema": "composeio.media/1", "live": live, "variants": list(v) or [variant()], "updated_at": 1.0}
