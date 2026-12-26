"""Every receipt on one exact name: `ComposeIOBus.subscribe_receipts` ([SPEC:CXC-INTENT-DELIVERY]
[REQ-BUS-RECEIPT-SUBSCRIPTION]).

An exact `subscribe` calls back only when the value CHANGED ([CXC-PS-DELIVERY]), so an instruction
sent twice with the same value acts once. `subscribe_receipts(name, cb)` calls `cb(message)` on every
STATE receipt of that name, a local publish and a transport delivery alike, and sits AFTER the kernel's
retained-command drop. The broker halves use a REAL mosquitto on 127.0.0.1 (a free port, no
persistence, stopped by pid); without `mosquitto` on the PATH they skip, saying so, after the local
half has run.
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import time

import pytest

from composebus.bus import ComposeIOBus
from composebus.namespace import Scope
from composebus.transport import BusMessage

NS = "unit/carousel/goto"
CMD = "unit/carousel/goto_cmd"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _Broker:
    def __init__(self, work):
        self.port = _free_port()
        self.conf = work / "mosquitto.conf"
        self.conf.write_text(f"listener {self.port} 127.0.0.1\nallow_anonymous true\n")
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([shutil.which("mosquitto"), "-c", str(self.conf)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.time() + 10
        while time.time() < end:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("mosquitto did not come up")

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)


def _need_broker():
    if shutil.which("mosquitto") is None:
        pytest.skip("no `mosquitto` on PATH: the REAL-broker half was NOT run")
    pytest.importorskip("paho.mqtt.client")


def _wait(pred, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _mqtt_bus(port, name):
    from composeio.transport_mqtt import MQTTTransport
    t = MQTTTransport(broker="127.0.0.1", port=port, client_id=name)
    bus = ComposeIOBus(name, global_transport=t)
    return bus, t


def _up(bus, t):
    bus.start(announce_time=False)
    assert _wait(lambda: t.is_connected), "the transport never connected to the loopback broker"


def _watch(bus, name):
    """A `subscribe` and a `subscribe_receipts` consumer of one name: (changes, receipts)."""
    changes: list = []
    receipts: list[BusMessage] = []
    bus.subscribe(name, lambda ns, new, old=None: changes.append(new))
    bus.subscribe_receipts(name, receipts.append)
    return changes, receipts


def test_scen_bus_receipt_subscription_equal_values(tmp_path):
    """SCEN-BUS-RECEIPT-SUBSCRIPTION-EQUAL-VALUES: five equal publishes, locally and over a real
    broker, reach the receipts callback five times with the publisher's source; the `subscribe`
    callback (the control) is called once."""
    # --- local: one bus, its own publish -----------------------------------------------------
    bus = ComposeIOBus("local")
    bus.start(announce_time=False)
    try:
        changes, receipts = _watch(bus, NS)
        for _ in range(5):
            bus.publish_state(NS, 2, source="agent")
        assert len(receipts) == 5, f"local: {len(receipts)} receipts for five publishes"
        assert all(isinstance(m, BusMessage) for m in receipts)
        assert [m.source for m in receipts] == ["agent"] * 5
        assert [m.value for m in receipts] == [2] * 5
        assert all(m.namespace == NS and m.retained is False for m in receipts)
        assert changes == [2], f"control: subscribe should be called once, got {changes}"
    finally:
        bus.stop()

    # --- a real broker: another bus publishes ------------------------------------------------
    _need_broker()
    broker = _Broker(tmp_path)
    broker.start()
    pub, pt = _mqtt_bus(broker.port, "pub-eq")
    rx, rt = _mqtt_bus(broker.port, "rx-eq")
    try:
        pub.register_namespace(NS, "json", scope=Scope.GLOBAL)
        rx.register_namespace(NS, "json", scope=Scope.GLOBAL)
        changes, receipts = _watch(rx, NS)
        _up(rx, rt)
        _up(pub, pt)
        time.sleep(0.5)                                 # both subscriptions are in place
        for _ in range(5):
            pub.publish_state(NS, 2, source="pub-agent")
        assert _wait(lambda: len(receipts) >= 5), f"broker: {len(receipts)} receipts of five"
        time.sleep(0.3)                                 # nothing beyond the five arrives
        assert len(receipts) == 5, f"broker: {len(receipts)} receipts for five publishes"
        assert [m.source for m in receipts] == ["pub-agent"] * 5
        assert [m.value for m in receipts] == [2] * 5
        assert all(m.namespace == NS for m in receipts)
        assert changes == [2], f"control: subscribe should be called once, got {changes}"
    finally:
        rx.stop()
        pub.stop()
        broker.stop()


def test_scen_bus_receipt_subscription_retained_copy(tmp_path):
    """SCEN-BUS-RECEIPT-SUBSCRIPTION-RETAINED-COPY: a retained copy on a declared command name sits
    on the broker before the subscriber starts; a live one follows. The callback runs once, for the
    live one, and `retained_dropped` is 1."""
    _need_broker()
    broker = _Broker(tmp_path)
    broker.start()
    pub, pt = _mqtt_bus(broker.port, "pub-ret")
    rx = None
    try:
        pub.register_namespace(CMD, "json", scope=Scope.GLOBAL)     # NOT declared: it retains
        _up(pub, pt)
        pub.publish_state(CMD, {"index": 2, "n": "stale"}, source="pub-agent")
        time.sleep(0.5)
        rx, rt = _mqtt_bus(broker.port, "rx-ret")
        rx.register_namespace(CMD, "json", scope=Scope.GLOBAL)
        rx.declare_command(CMD)
        receipts: list[BusMessage] = []
        rx.subscribe_receipts(CMD, receipts.append)
        _up(rx, rt)
        assert _wait(lambda: rx.get_namespace(CMD).retained_dropped >= 1), \
            "premise: the broker's retained copy never reached the subscriber's bus"
        assert receipts == [], f"a retained command reached subscribe_receipts: {receipts}"
        # control: the live one is delivered
        pub.publish_state(CMD, {"index": 2, "n": "live"}, source="pub-agent")
        assert _wait(lambda: len(receipts) >= 1), "the live command was not delivered"
        time.sleep(0.3)
        assert [m.value for m in receipts] == [{"index": 2, "n": "live"}]
        assert receipts[0].retained is False and receipts[0].source == "pub-agent"
        assert rx.get_namespace(CMD).retained_dropped == 1
    finally:
        if rx is not None:
            rx.stop()
        pub.stop()
        broker.stop()


@pytest.mark.parametrize("name", ["a/*", "*", "a/*/b", "a/#", "a/+"])
def test_subscribe_receipts_refuses_a_pattern(name):
    """REQ-BUS-RECEIPT-SUBSCRIPTION: a glob is refused with ValueError (as are MQTT wildcards, as
    `subscribe` refuses them) and leaves no dead namespace behind; control: an exact name is taken."""
    bus = ComposeIOBus("glob")
    with pytest.raises(ValueError):
        bus.subscribe_receipts(name, lambda m: None)
    assert name not in bus.namespaces
    bus.subscribe_receipts("a/b", lambda m: None)
    assert "a/b" in bus.namespaces
