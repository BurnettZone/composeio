"""The command rule against a REAL mosquitto on 127.0.0.1 and the real MQTT transport.

[SPEC:CXC-COMPOSEBUS-KERNEL] [CXC-CBK-COMMAND-NAMESPACE]. The in-memory tests hand the
`retained` flag over directly; here the flag is the broker's own. Only loopback is ever used
(the broker listens on 127.0.0.1 on a free port, no persistence), and it is stopped by its
pid at the end. Without `mosquitto` on the PATH every test here skips, saying so.
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time

import pytest

paho = pytest.importorskip("paho.mqtt.client")

from composebus.bus import ComposeIOBus                                  # noqa: E402
from composebus.namespace import Scope                                   # noqa: E402
from composeio.transport_mqtt import MQTTTransport                       # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("mosquitto") is None,
    reason="no `mosquitto` on PATH: the REAL-broker command rows were NOT run")

CMD = "unit/job/submit"
STATE_NS = "unit/job/status"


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
        # Nothing kept over a restart, said rather than left to the default: a restart loses every
        # retained value, which the reassert scenarios depend on.
        self.conf.write_text(f"listener {self.port} 127.0.0.1\nallow_anonymous true\npersistence false\n")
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


@pytest.fixture
def broker(tmp_path):
    b = _Broker(tmp_path)
    b.start()
    try:
        yield b
    finally:
        b.stop()


def _wait(pred, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _retained_topics(port, settle=1.0):
    """What a FRESH raw subscriber is handed with the retain flag set (no composeio code)."""
    got: list[str] = []

    def on_connect(c, u, f, rc, p=None):
        c.subscribe("composeio/#", qos=1)

    def on_message(c, u, m):
        if m.retain:
            got.append(m.topic)

    from composeio.paho_compat import new_paho_client
    c = new_paho_client(mqtt=paho, client_id=f"probe-{time.monotonic_ns()}",
                        protocol=paho.MQTTv5)
    c.on_connect, c.on_message = on_connect, on_message
    c.connect("127.0.0.1", port)
    c.loop_start()
    time.sleep(settle)
    c.loop_stop()
    c.disconnect()
    return got


def _bus(broker, name):
    t = MQTTTransport(broker="127.0.0.1", port=broker.port, client_id=name)
    return ComposeIOBus(name, global_transport=t), t


def _up(bus, t):
    bus.start(announce_time=False)
    assert _wait(lambda: t.is_connected), "the transport never connected to the loopback broker"


def _declare(bus, ns, *, command):
    bus.register_namespace(ns, "json", scope=Scope.GLOBAL)
    if command:
        bus.declare_command(ns)


def _ends(topics, ns):
    return any(tp.endswith("/" + ns) for tp in topics)


def test_the_broker_keeps_no_copy_of_a_declared_command_and_keeps_the_state(broker):
    pub, t = _bus(broker, "pub")
    _declare(pub, CMD, command=True)
    _declare(pub, STATE_NS, command=False)
    _up(pub, t)
    try:
        pub.publish_state(CMD, {"job_id": "J1"}, source="pub")
        pub.publish_state(STATE_NS, {"s": 1}, source="pub")
        time.sleep(0.5)
        held = _retained_topics(broker.port)
        assert _ends(held, STATE_NS), "the control state was not retained: the probe is blind"
        assert not _ends(held, CMD), f"the broker kept a command: {held}"
    finally:
        pub.stop()


def _consumer(broker, *, command):
    rx, t = _bus(broker, f"rx-{command}")
    got: list = []
    _declare(rx, CMD, command=command)
    rx.subscribe(CMD, lambda ns, v, old=None: got.append(("exact", v)))
    rx.subscribe_pattern("unit/*", lambda ns, v, old=None: got.append(("pattern", ns)))
    _up(rx, t)
    return rx, got


def test_a_retained_command_from_an_undeclaring_publisher_is_dropped_by_a_declared_consumer(broker):
    pub, t = _bus(broker, "pub")
    _declare(pub, CMD, command=False)                    # the publisher forgot to declare
    _up(pub, t)
    pub.publish_state(CMD, {"job_id": "J1"}, source="pub")
    time.sleep(0.5)
    assert _ends(_retained_topics(broker.port), CMD), "premise: the broker holds the command"
    rx, got = _consumer(broker, command=True)
    ctl, ctl_got = _consumer(broker, command=False)
    try:
        assert _wait(lambda: ("exact", {"job_id": "J1"}) in ctl_got), \
            "control: an undeclared consumer was not handed the retained copy"
        assert _wait(lambda: rx.get_namespace(CMD).retained_dropped >= 1)
        assert ("exact", {"job_id": "J1"}) not in got
        assert ("pattern", CMD) not in got, "a pattern subscriber acted on a retained command"
    finally:
        rx.stop()
        ctl.stop()
        pub.stop()


def test_a_late_declaration_clears_the_reconnect_reassert_on_a_real_broker(broker):
    pub, t = _bus(broker, "pub-late")
    _declare(pub, CMD, command=False)
    _declare(pub, STATE_NS, command=False)
    _up(pub, t)
    try:
        pub.publish_state(CMD, {"job_id": "J1"}, source="pub")
        pub.publish_state(STATE_NS, {"s": 1}, source="pub")
        time.sleep(0.5)
        assert _ends(_retained_topics(broker.port), CMD)          # premise
        pub.declare_command(CMD)                                  # LATE
        broker.stop()                                             # the broker loses its copies
        broker.start()                                            # same port, no persistence
        assert _wait(lambda: _ends(_retained_topics(broker.port, 0.5), STATE_NS), 20), \
            "control: the transport did not re-assert the ordinary state after the reconnect"
        assert not _ends(_retained_topics(broker.port), CMD), \
            "the transport re-asserted a late-declared command, retained"
    finally:
        pub.stop()


# --------------------------------------------------------------------------- #
# The human's composed message: a relay restart must not send it again.
# --------------------------------------------------------------------------- #
def _relay_restart(broker, *, first_text):
    """Publish `first_text` as the console composer does (a plain GLOBAL state), then START the
    relay afterwards. Returns (raw frames the broker handed a listener, the relay bus)."""
    import sys
    from pathlib import Path
    pub_dir = str(Path(__file__).resolve().parents[2] / "compose_projects" / "intelligence" / "publisher")
    if pub_dir not in sys.path:
        sys.path.insert(0, pub_dir)
    import channel_bridge

    composer, ct = _bus(broker, "console-composer")
    _up(composer, ct)
    composer.register_namespace("intelligence/zz/compose", "json", scope=Scope.GLOBAL)
    composer.publish_state("intelligence/zz/compose", {"text": first_text}, source="composer")
    time.sleep(0.5)
    composer.stop()

    frames: list[tuple[str, bytes]] = []
    from composeio.paho_compat import new_paho_client
    listener = new_paho_client(mqtt=paho, client_id=f"listen-{time.monotonic_ns()}",
                               protocol=paho.MQTTv5)
    listener.on_connect = lambda c, u, f, rc, p=None: c.subscribe("#", qos=1)
    listener.on_message = lambda c, u, m: frames.append((m.topic, bytes(m.payload)))
    listener.connect("127.0.0.1", broker.port)
    listener.loop_start()
    time.sleep(0.5)
    relay, rt = _bus(broker, "relay")
    _up(relay, rt)
    stop = threading.Event()
    th = threading.Thread(target=channel_bridge.run, args=("zz", f"mqtt://127.0.0.1:{broker.port}"),
                          kwargs=dict(bus=relay, stop=stop, reclaim_poll_s=0.2), daemon=True)
    th.start()
    time.sleep(2.0)
    return frames, relay, listener, stop, th


def test_a_relay_restart_does_not_send_the_last_composed_message_again(broker):
    frames, relay, listener, stop, th = _relay_restart(broker, first_text="STALE-MESSAGE")
    try:
        sent = [f for f in frames if b"STALE-MESSAGE" in f[1] and not f[0].endswith("/compose")]
        assert sent == [], f"a relay restart re-sent the human's last message: {sent}"
        assert relay.get_namespace("intelligence/zz/compose").command is True
        assert _wait(lambda: relay.get_namespace("intelligence/zz/compose").retained_dropped >= 1), \
            "the broker's retained copy was not seen and dropped (premise)"
        # control: the relay is alive and a LIVE composed message is forwarded to the raw channel
        live, lt = _bus(broker, "console-composer-2")
        _up(live, lt)
        live.register_namespace("intelligence/zz/compose", "json", scope=Scope.GLOBAL)
        live.publish_state("intelligence/zz/compose", {"text": "LIVE-MESSAGE"}, source="composer")
        assert _wait(lambda: any(t == "intelligence/zz/in" and b"LIVE-MESSAGE" in b for t, b in frames)), \
            "control: a live composed message was not forwarded (the relay or the probe is blind)"
        live.stop()
    finally:
        stop.set()
        th.join(5)
        listener.loop_stop()
        listener.disconnect()
        relay.stop()
