"""Fixtures for the media-lane tests, spec 108 [SPEC:BUS-MEDIA-LANE].

THE REAL BROKER. A throwaway mosquitto on 127.0.0.1, one per test, on its own port, stopped by
its own pid (as `test_mqtt_no_local_real.py` does). Its log is written to a file with every log
type on, so a test can read the BROKER's own account of what happened: which clients connected
under which ids, which filters each subscribed, and each PUBLISH's QoS and retain flag. A broker
that cannot be started is a skip with a reason; a broker that starts and misbehaves is a failure.

Topics used: `_media/test/...` for frames and names under `mltest/` for bus state.
"""
from __future__ import annotations

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

GOLDEN = Path(__file__).parent / "golden"
#: The lanes' configured media_bytes_per_s in these tests (required, no default): 2 MB/s, above
#: the full test stream (983040 B/s), so no test frame is shed unless a test says so.
MEDIA_RATE = 2_000_000.0
RELAY_PATH = Path(__file__).resolve().parents[3] / "compose_projects" / "media_relay" / "relay.py"


def load_relay():
    """The relay module, loaded BY FILE PATH (it lives outside the python package, in
    compose_projects/), as test_carousel_kiosk.py loads the kiosk: no sys.path change."""
    import importlib.util
    import sys
    name = "_mltest_media_relay"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, RELAY_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


#: The send buffer a test pins on a publishing lane socket, so the path's buffering is the
#: test's and not the OS's. A loopback socket's send buffer autotunes: on macOS to about 0.5 MB
#: during a stall, on Linux toward net.ipv4.tcp_wmem's maximum (4 MB on Ubuntu 24.04). There a
#: 1.9 MB frame goes into the kernel at once, so it is written to the socket and nothing waits
#: in paho (CI run 51873651820). Linux doubles a requested SO_SNDBUF; both readings are accepted.
PINNED_SNDBUF = 65536


def pin_send_buffer(lane_client, size: int = PINNED_SNDBUF) -> int:
    """Pin SO_SNDBUF on ``lane_client``'s connected paho socket and return the size the OS
    reports. Fails, rather than going on, if there is no socket or the OS kept a larger buffer:
    a test built on an unpinned buffer would again measure the OS's defaults. The pin lasts
    for this socket only; a reconnect opens a new one with the OS default."""
    sock = lane_client.client.socket()
    assert sock is not None, "the lane connection has no socket to pin"
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, size)
    got = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
    assert got <= 2 * size, f"SO_SNDBUF {size} asked, the OS kept {got}"
    return got


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Broker:
    """One running mosquitto and its log."""

    def __init__(self, port: int, log: Path, proc):
        self.port = port
        self.log = log
        self.proc = proc

    def log_text(self) -> str:
        try:
            return self.log.read_text(errors="replace")
        except FileNotFoundError:
            return ""

    def clients(self) -> list:
        """Client ids the broker saw connect, in order."""
        return re.findall(r"New client connected from \S+ as (\S+) \(", self.log_text())

    def subscriptions(self, client_id: str) -> list:
        """Topic filters `client_id` subscribed, from the broker's subscribe log lines."""
        pat = re.compile(rf"^\d+: {re.escape(client_id)} \d+ (\S+)$", re.M)
        return pat.findall(self.log_text())

    def publishes(self, client_id: str) -> list:
        """(qos, retain, topic, bytes) of each PUBLISH the broker received from `client_id`."""
        pat = re.compile(rf"Received PUBLISH from {re.escape(client_id)} "
                         r"\(d\d, q(\d), r(\d), m\d+, '([^']*)', \.\.\. \((\d+) bytes\)\)")
        return [(int(q), int(r), t, int(n)) for q, r, t, n in pat.findall(self.log_text())]


@pytest.fixture
def media_broker(tmp_path):
    """-> start(extra="") -> Broker, ``extra`` being more lines of mosquitto configuration
    (for example ``max_packet_size 1000000``). Skips (with its reason) when mosquitto is not on
    PATH."""
    exe = shutil.which("mosquitto")
    if exe is None:
        pytest.skip("no `mosquitto` on PATH: the real-broker rows of spec 108 were NOT run")
    procs = []

    def start(extra: str = "") -> Broker:
        port = _free_port()
        log = tmp_path / f"mosquitto-{port}.log"
        conf = tmp_path / f"mosquitto-{port}.conf"
        conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n"
                        f"persistence false\nmax_queued_messages 0\n"
                        f"log_dest file {log}\nlog_type all\nconnection_messages true\n"
                        f"{extra}")
        proc = subprocess.Popen([exe, "-c", str(conf)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        procs.append(proc)
        end = time.time() + 10
        while time.time() < end:
            if proc.poll() is not None:
                pytest.skip("mosquitto refused the test configuration: the row was NOT run")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return Broker(port, log, proc)
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("mosquitto did not come up")

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)


class RawWatcher:
    """A raw MQTT 5 client on the broker, OUTSIDE every library under test: it records
    (topic, payload, qos, retain) of what the broker delivered to it."""

    def __init__(self, port: int, topic_filter: str, client_id: str = "mltest-watcher"):
        import paho.mqtt.client as mqtt
        from composeio.paho_compat import new_paho_client
        self.msgs = []
        self._lock = threading.Lock()
        self.c = new_paho_client(mqtt=mqtt, client_id=client_id, protocol=mqtt.MQTTv5)
        self.subscribed = threading.Event()
        self.c.on_subscribe = lambda *a, **k: self.subscribed.set()
        self.c.on_connect = lambda c, u, f, rc, p=None: c.subscribe(topic_filter, qos=0)
        self.c.on_message = self._on_message
        self.c.connect("127.0.0.1", port)
        self.c.loop_start()
        assert self.subscribed.wait(5), "the watcher never subscribed"

    def _on_message(self, c, u, m):
        with self._lock:
            self.msgs.append((m.topic, bytes(m.payload), m.qos, int(m.retain), time.monotonic()))

    def snapshot(self) -> list:
        with self._lock:
            return list(self.msgs)

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


def wait_until(pred, timeout: float = 10.0, step: float = 0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class App:
    """A ComposeIO app on the real broker: a bus over a real MQTTTransport."""

    def __init__(self, port: int, client_id: str):
        from composeio.bus import ComposeIOBus
        from composeio.transport_mqtt import MQTTTransport
        self.t = MQTTTransport(broker="127.0.0.1", port=port, client_id=client_id)
        self.bus = ComposeIOBus(bus_id=client_id, global_transport=self.t)
        self.bus.start(announce_time=False)
        assert wait_until(lambda: self.t.is_connected, 10), "the control transport never connected"

    def stop(self):
        try:
            self.bus.stop()
        finally:
            self.t.stop()
