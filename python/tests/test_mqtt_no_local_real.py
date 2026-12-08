"""A bus that publishes what it imports gets ZERO echoes over a real broker.

THE DEFECT.  Same-name export + import of one namespace over MQTT: the broker
returned every publish to the publishing client, and a burst larger than the
bus's memory of what it had sent ended on a stale value (see
`test_bus_self_echo_burst.py`).  The transport now subscribes with the MQTT 5
`noLocal` option, so the echo never arrives.

These run against a throwaway mosquitto on 127.0.0.1 that each test starts on
its own port and stops by its own pid, with real paho, as
`test_retained_reassert_real.py` does.  A broker that cannot be started is a
skip with a reason, as there; a broker that starts and misbehaves is a failure.

`echoes` is counted at the TRANSPORT's `subscribe_all`, before the bus's own
fingerprint suppressor sees anything, so a pass cannot come from the fallback.
`test_the_counter_can_fail` is the control: the same run with `no_local=False`
must count the echoes.
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time

import pytest

paho = pytest.importorskip("paho.mqtt.client")

from composeio.bus import ComposeIOBus                      # noqa: E402
from composeio.namespace import Scope                       # noqa: E402
from composeio.paho_compat import new_paho_client           # noqa: E402
from composeio.transport_mqtt import MQTTTransport          # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("mosquitto") is None,
    reason="no `mosquitto` on PATH: the real-broker noLocal rows were NOT run")

TOPIC_FILTER = "composeio/+/burst/x"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def start_broker(tmp_path):
    """-> start(extra_conf='') -> port.  Each broker is stopped by its own pid."""
    procs = []

    def start(extra_conf: str = "") -> int:
        port = _free_port()
        conf = tmp_path / f"mosquitto-{port}.conf"
        conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n"
                        f"persistence false\n"
                        # the observer must not lose messages to the broker's
                        # default queue limit (1000) when the burst is faster
                        # than it reads: that would be the test's loss, not the
                        # code's
                        f"max_queued_messages 0\n{extra_conf}")
        proc = subprocess.Popen([shutil.which("mosquitto"), "-c", str(conf)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        procs.append(proc)
        end = time.time() + 10
        while time.time() < end:
            if proc.poll() is not None:
                pytest.skip("mosquitto refused this configuration "
                            f"({extra_conf.strip()!r}): the row was NOT run")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return port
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


class Observer:
    """A raw v5 subscriber WITHOUT noLocal on the same topic: it sees what the
    broker delivered, in order, so the test knows the broker processed it all."""

    def __init__(self, port):
        self.values = []
        self._lock = threading.Lock()
        self.c = new_paho_client(mqtt=paho, client_id="observer",
                                 protocol=paho.MQTTv5)
        self.subscribed = threading.Event()
        self.c.on_subscribe = lambda *a, **k: self.subscribed.set()
        self.c.on_connect = lambda c, u, f, rc, p=None: c.subscribe(
            TOPIC_FILTER, qos=1)
        self.c.on_message = self._on_message
        self.c.connect("127.0.0.1", port)
        self.c.loop_start()
        assert self.subscribed.wait(5), "the observer never subscribed"

    def _on_message(self, c, u, m):
        with self._lock:
            self.values.append(m.payload)

    def count(self):
        with self._lock:
            return len(self.values)

    def wait_for(self, n, timeout):
        end = time.time() + timeout
        while time.time() < end and self.count() < n:
            time.sleep(0.02)
        return self.count()

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


class Run:
    """A bus over a real MQTTTransport that exports AND imports `burst/x`."""

    def __init__(self, port, client_id, **transport_kw):
        self.t = MQTTTransport(broker="127.0.0.1", port=port,
                               client_id=client_id, **transport_kw)
        self.echoes = []
        self.t.subscribe_all(lambda m: self.echoes.append(m.value))
        self.t.subscribe_pattern("burst/*")      # the import: matches our own export
        self.bus = ComposeIOBus(bus_id=client_id, global_transport=self.t)
        self.bus.ensure_namespace("burst/x", scope=Scope.GLOBAL)
        self.bus.start(announce_time=False)
        end = time.time() + 10
        while time.time() < end and not self.t.is_connected:
            time.sleep(0.02)
        assert self.t.is_connected, "the transport never connected"

    def stop(self):
        self.t.stop()


def _burst_and_settle(port, run, obs, n):
    for i in range(n):
        run.bus.publish_state("burst/x", i, source="test")
    assert obs.wait_for(n, 60) == n, "the broker did not deliver the whole burst"
    time.sleep(1.0)       # an echo, if the broker were to send one, is behind it


def test_a_17000_burst_of_a_same_name_export_and_import_ends_on_the_last_value_with_zero_echoes(
        start_broker):
    n = 17000             # past the fallback memory's hard cap (16384)
    port = start_broker()
    obs = Observer(port)
    run = Run(port, "burst-a")
    try:
        _burst_and_settle(port, run, obs, n)
        assert len(run.echoes) == 0, (
            f"{len(run.echoes)} of this bus's own publishes came back from the broker")
        assert run.bus.get_state("burst/x") == n - 1
        assert run.bus.self_echo_early_evictions == 0
    finally:
        run.stop()
        obs.close()


def test_a_publish_30_seconds_after_its_predecessor_gets_no_echo_of_either(
        start_broker):
    """The late-echo case: 'old', the bus's clock 31 s later, 'new'.  The
    fingerprint memory would have aged 'old' out by then (so a late echo of it
    would overwrite 'new'); with noLocal there is nothing to arrive late."""
    port = start_broker()
    obs = Observer(port)
    run = Run(port, "burst-b")
    clock = [1000.0]
    run.bus._echo_clock = lambda: clock[0]
    try:
        run.bus.publish_state("burst/x", "old", source="test")
        clock[0] += 31.0
        run.bus.publish_state("burst/x", "new", source="test")
        assert obs.wait_for(2, 10) == 2
        time.sleep(1.0)
        assert run.echoes == []
        assert run.bus.get_state("burst/x") == "new"
    finally:
        run.stop()
        obs.close()


def test_the_counter_can_fail_without_no_local_the_broker_does_echo(start_broker):
    """THE CONTROL: the same run with noLocal off counts every echo, so the zero
    above is the broker's behaviour and not a counter that cannot see."""
    n = 300
    port = start_broker()
    obs = Observer(port)
    run = Run(port, "burst-c", no_local=False)
    try:
        for i in range(n):
            run.bus.publish_state("burst/x", i, source="test")
        assert obs.wait_for(n, 30) == n
        end = time.time() + 5
        while time.time() < end and len(run.echoes) < n:
            time.sleep(0.02)
        assert len(run.echoes) == n
    finally:
        run.stop()
        obs.close()


def test_a_broker_that_speaks_only_mqtt_311_refuses_the_connection_loudly(
        start_broker):
    """What happens where noLocal does not exist.  The transport requires MQTT 5
    (paho does not fall back), so on a 3.1.1-only broker it never connects, and
    says why; it never connects quietly without noLocal."""
    port = start_broker("accept_protocol_versions 3, 4\n")
    probe = new_paho_client(mqtt=paho, client_id="probe", protocol=paho.MQTTv5)
    refused = threading.Event()
    probe.on_connect = lambda c, u, f, rc, p=None: (
        refused.set() if rc != 0 else None)
    probe.connect("127.0.0.1", port)
    probe.loop_start()
    if not refused.wait(5):
        probe.loop_stop()
        pytest.skip("this mosquitto accepted MQTT 5 on a 3.1.1-only listener: "
                    "the row was NOT run")
    probe.loop_stop()
    t = MQTTTransport(broker="127.0.0.1", port=port, client_id="v311-refused")
    t.start()
    try:
        end = time.time() + 5
        while time.time() < end and "unsupported protocol" not in str(
                t.health().get("last_error", "")).lower():
            time.sleep(0.05)
        health = t.health()
        assert health["connected"] is False
        assert "unsupported protocol" in str(health.get("last_error", "")).lower()
    finally:
        t.stop()
