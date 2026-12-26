"""A ComposeApp across stop() and start().

1. RESTART. A restarted app (stop, a fresh
   transport connected, start) must hear, once, each of these:
     tell      a tell for a command setup() declares      -> on_command
     import-s  import_namespace, a STATE                  -> the internal bus namespace
     import-e  import_namespace, an EVENT                 -> the internal bus namespace's events
     export    an exported internal name                  -> reaches the broker
   and, for an app built by from_config (which runs no setup()), a tell for a command the
   config declares.
   The no-op subscribers that make a bus ask its transports for a name are counted too: a
   restart must not pile them up.

   NOT covered, and not claimed: callbacks an app or a module adds itself in setup() or
   on_ready() across a restart, and what a start() that raised leaves up.

2. A dictionary publish that raises does not stop a later start().

Two wires: the in-process Hub (broker rules) and a real mosquitto with a raw paho peer that
shares no code with composebus. A fresh transport per run is what stop() forces: stop()
disconnects and drops every transport.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time

import pytest

from composeio.app import ArgSpec, ComposeApp, _ignore_change, _ignore_event
from composeio.bus import ComposeIOBus
from composeio.paho_compat import new_paho_client

from ._door_hub import Hub, HubPort

MODE = ArgSpec("mode", "enum", human="The mode.", values=["idle", "setup", "running"])
MODES = ("idle", "setup", "running")
NOOP_NAMES = ("ext/knob", "ext/evt", "rs/cmd/set_mode")
CONFIG = """
app:
  id: cfg
  commands:
    - name: cfg_mode
      human: Switches the mode.
      agent: switch the mode
      args:
        - {name: mode, type: enum, values: [idle, setup, running], human: The mode.}
"""


class Restartable(ComposeApp):
    APP_ID = "rs"

    def __init__(self):
        super().__init__()
        self.heard = []
        # The test's own listeners go on ONCE, here: one added in setup() is added again at
        # every start (a separate, open matter), and would count each delivery twice.
        self._internal_bus.subscribe("knob", lambda ns, new, old: self.heard.append(("import-s", new)))
        self._internal_bus.subscribe_events(
            "evt", lambda ns, et, data: self.heard.append(("import-e", (data or {}).get("n"))))

    def setup(self):
        self.command("set_mode", [MODE], human="Switches the mode.", agent="switch the mode")
        self.import_namespace("ext/knob", "knob")
        self.import_namespace("ext/evt", "evt")
        self.register("out", engine="json", export=True)

    def on_command(self, name, args, caller):
        self.heard.append(("tell", args["mode"]))


def _until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _expect(run):
    return {("tell", MODES[run]), ("import-s", run + 10), ("import-e", run + 20)}


def _not_once(app, run):
    """The expected deliveries not heard exactly once, each with the times it was heard."""
    return sorted((k, v, app.heard.count((k, v))) for k, v in _expect(run) if app.heard.count((k, v)) != 1)


def _noop_counts(app):
    """How many no-op subscribers each tell or import name holds on the external bus."""
    out = {}
    for name in NOOP_NAMES:
        ns = app.external_bus.get_namespace(name)
        out[name] = (ns._subscribers.count(_ignore_change), ns._event_subscribers.count(_ignore_event))
    return out


NOOPS_ONCE = {"ext/knob": (1, 1), "ext/evt": (1, 1), "rs/cmd/set_mode": (1, 0)}


# --------------------------------------------------------------------------------------- #
# the Hub wire
# --------------------------------------------------------------------------------------- #
def _hub_run(hub, app, run):
    app.connect_transport_instance("hub", hub.port(f"app-{run}"))
    app.start()
    peer = ComposeIOBus(bus_id=f"peer-{run}")
    peer.attach_connector(hub.port(f"peer-{run}"), "global")
    peer.start(announce_time=False)
    peer.publish_state("rs/cmd/set_mode", {"mode": MODES[run]}, source="agent-a1")
    peer.publish_state("ext/knob", run + 10, source="peer")
    peer.publish_event("ext/evt", "poke", data={"n": run + 20}, source="peer")
    mark = len(hub.log)
    app.publish("out", {"run": run})
    exported = any(m["ns"] == "out" and m["val"] == {"run": run} for m in hub.log[mark:])
    missing = _not_once(app, run) + ([] if exported else ["export"])
    noops = _noop_counts(app)
    app.stop()
    peer.stop()
    return missing, noops


def test_restart_hears_every_kind_hub():
    hub, app = Hub(), Restartable()
    got = {run: _hub_run(hub, app, run) for run in range(3)}
    assert {r: m for r, (m, _) in got.items()} == {0: [], 1: [], 2: []}, \
        f"not heard once after a restart, per run: {got}"
    assert {r: n for r, (_, n) in got.items()} == {0: NOOPS_ONCE, 1: NOOPS_ONCE, 2: NOOPS_ONCE}, \
        f"no-op subscribers piled up over restarts: {got}"


# --------------------------------------------------------------------------------------- #
# a real broker, a raw peer
# --------------------------------------------------------------------------------------- #
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def broker(tmp_path):
    pytest.importorskip("paho.mqtt.client")
    exe = shutil.which("mosquitto") or next((p for p in ("/opt/homebrew/sbin/mosquitto", "/usr/sbin/mosquitto")
                                              if os.path.exists(p)), None)
    if exe is None:
        pytest.skip("mosquitto is not installed")
    port = _free_port()
    conf = tmp_path / "m.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    proc = subprocess.Popen([exe, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    yield port
    proc.terminate()
    proc.wait(10)


class RawPeer:
    """A raw paho client: publishes composeio frames by hand and records `composeio/#`."""

    def __init__(self, port):
        import paho.mqtt.client as paho

        self.msgs, self.lock = [], threading.Lock()
        self.c = new_paho_client(mqtt=paho, client_id=f"restart-peer-{time.monotonic_ns()}",
                                 protocol=paho.MQTTv311)
        self.c.on_message = self._on
        self.c.connect("127.0.0.1", port)
        self.c.subscribe("composeio/#", qos=1)
        self.c.loop_start()
        time.sleep(0.3)

    def _on(self, _c, _u, m):
        try:
            body = json.loads(m.payload.decode())
        except Exception:  # noqa: BLE001
            body = None
        with self.lock:
            self.msgs.append({"topic": m.topic, "retain": bool(m.retain), "body": body})

    def send(self, ns, body):
        self.c.publish(f"composeio/global/{ns}", json.dumps(body), qos=1).wait_for_publish()

    def saw(self, ns, val):
        with self.lock:
            return any(m["topic"].endswith("/" + ns) and isinstance(m["body"], dict)
                       and m["body"].get("val") == val and not m["retain"] for m in self.msgs)

    def stop(self):
        self.c.loop_stop()
        self.c.disconnect()


def _frame(ns, typ, src, **kw):
    return {"ns": ns, "type": typ, "src": src, "ts": time.time(), "scope": "global", "seq": 0, **kw}


def _mqtt_run(port, raw, app, run):
    app.connect_transport("mqtt", broker="127.0.0.1", port=port)
    app.start()
    assert _until(lambda: app._transports["mqtt"].is_connected), "the app's transport never connected"
    time.sleep(0.5)                                     # the SUBACKs
    raw.send("rs/cmd/set_mode", _frame("rs/cmd/set_mode", "state", "agent-a1", val={"mode": MODES[run]}))
    raw.send("ext/knob", _frame("ext/knob", "state", "peer", val=run + 10))
    raw.send("ext/evt", _frame("ext/evt", "event", "peer", evt="poke", data={"n": run + 20}))
    _until(lambda: _expect(run) <= set(app.heard), 3.0)
    time.sleep(0.3)                                     # a second copy would arrive now
    app.publish("out", {"run": run})
    exported = _until(lambda: raw.saw("out", {"run": run}), 3.0)
    missing = _not_once(app, run) + ([] if exported else ["export"])
    app.stop()
    return missing


def test_restart_hears_every_kind_mosquitto(broker):
    raw, app = RawPeer(broker), Restartable()
    try:
        got = {run: _mqtt_run(broker, raw, app, run) for run in range(3)}
    finally:
        raw.stop()
    assert got == {0: [], 1: [], 2: []}, f"not heard once after a restart, per run: {got}"


# --------------------------------------------------------------------------------------- #
# a from_config app's commands
# --------------------------------------------------------------------------------------- #
class Configured(ComposeApp):
    def __init__(self, app_id=None):
        super().__init__(app_id=app_id)
        self.heard = []

    def on_command(self, name, args, caller):
        self.heard.append(args["mode"])


def _configured(tmp_path):
    path = tmp_path / "cfg.compose.yaml"
    path.write_text(CONFIG)
    return Configured.from_config(str(path))


def test_restart_hears_config_commands_hub(tmp_path):
    hub, app = Hub(), _configured(tmp_path)
    for run in range(3):
        app.connect_transport_instance("hub", hub.port(f"app-{run}"))
        app.start()
        peer = ComposeIOBus(bus_id=f"peer-{run}")
        peer.attach_connector(hub.port(f"peer-{run}"), "global")
        peer.start(announce_time=False)
        peer.publish_state("cfg/cmd/cfg_mode", {"mode": MODES[run]}, source="agent-a1")
        app.stop()
        peer.stop()
    assert app.heard == list(MODES)


def test_restart_hears_config_commands_mosquitto(broker, tmp_path):
    raw, app = RawPeer(broker), _configured(tmp_path)
    try:
        for run in range(3):
            app.connect_transport("mqtt", broker="127.0.0.1", port=broker)
            app.start()
            assert _until(lambda: app._transports["mqtt"].is_connected), "never connected"
            time.sleep(0.5)                             # the SUBACKs
            raw.send("cfg/cmd/cfg_mode", _frame("cfg/cmd/cfg_mode", "state", "agent-a1",
                                                val={"mode": MODES[run]}))
            _until(lambda: len(app.heard) > run, 3.0)
            time.sleep(0.3)
            app.stop()
    finally:
        raw.stop()
    assert app.heard == list(MODES)


# --------------------------------------------------------------------------------------- #
# a dictionary publish that raises, then a retry
# --------------------------------------------------------------------------------------- #
class DictSendFails(HubPort):
    def send(self, message):
        if message.namespace.startswith("_dict"):
            raise OSError("link write failed")
        super().send(message)


def test_start_retries_after_a_dictionary_publish_raised():
    hub, app = Hub(), Restartable()
    app.connect_transport_instance("hub", DictSendFails(hub, "broken"))
    with pytest.raises(OSError):
        app.start()
    app.connect_transport_instance("hub", hub.port("good"))
    try:
        app.start()                      # must not raise
        assert app._started
    finally:
        app.stop()
