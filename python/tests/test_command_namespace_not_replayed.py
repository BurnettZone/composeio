"""A command is never replayed: a command namespace is not retained, and a retained
delivery on one is never acted on.

[SPEC:CXC-COMPOSEBUS-KERNEL] [CXC-CBK-COMMAND-NAMESPACE].

THE DEFECT. `RETAIN_BY_TYPE[STATE]` is True, and a command is published as STATE, so the
broker keeps the last command. A service that restarts subscribes again, the broker hands it
the retained copy as a NEW message, and the service acts on it a second time: one `submit`
printed twice [ran]. The transport's own reconnect replay
([CXC-SOB-RETAINED-REASSERT-ON-RECONNECT]) repeats the same command from the PUBLISHER side
on every CONNACK, with no restart at all.

THE RULE. A namespace declared a command (`bus.declare_command`) is (1) published with `BusMessage.retain =
False`, so no broker keeps it and the transport does not cache it for reassert, and (2) on
receipt, a delivery flagged `retained` is dropped and counted, never handed to a subscriber,
because a publisher the receiver does not control may not have declared it.

Every test has its negative control: an ordinary STATE namespace is still retained and still
replayed, and a LIVE command is still delivered.  An instrument that can only report success
is not an instrument.

The in-process broker below applies the same rule the MQTT transport applies (retain a STATE
unless the message says not to); the MQTT leg runs the real `MQTTTransport` on a fake paho.
No network, no real broker.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from composebus.bus import ComposeIOBus
from composebus.namespace import Scope
from composebus.transport import BusMessage, MessageType, Transport
from composebus.bus import pattern_matches

_SERVICES = Path(__file__).resolve().parents[2] / "services"
if str(_SERVICES) not in sys.path:
    sys.path.insert(0, str(_SERVICES))

CMD = "unit/job/submit"
STATE_NS = "unit/job/status"


# --------------------------------------------------------------------------- #
# An in-process broker: filters, a retained store, retained flag on replay.
# --------------------------------------------------------------------------- #
class Broker:
    def __init__(self):
        self.ports: list[Port] = []
        self.retained: dict[str, str] = {}

    def publish(self, msg: BusMessage):
        wire = json.dumps(msg.to_json())
        # The transport's rule: STATE is retained, unless the message says it must not be.
        if msg.type is MessageType.STATE and getattr(msg, "retain", True):
            self.retained[msg.namespace] = wire
        for p in list(self.ports):
            p.offer(wire, False)


class Port(Transport):
    def __init__(self, broker: Broker):
        self.b = broker
        self.filters: set[str] = set()
        self.alls = []
        self.up = False

    def offer(self, wire: str, retained: bool):
        d = json.loads(wire)
        if not self.up or not any(pattern_matches(f, d["ns"]) for f in self.filters):
            return
        m = BusMessage.from_json(d)
        m.retained = retained
        for cb in self.alls:
            cb(m)

    def _add(self, f):
        self.filters.add(f)
        if self.up:
            for ns, wire in list(self.b.retained.items()):
                if pattern_matches(f, ns):
                    self.offer(wire, True)

    def subscribe(self, ns, cb):
        self._add(ns)

    def subscribe_pattern(self, p):
        self._add(p)

    def subscribe_all(self, cb):
        self.alls.append(cb)

    def unsubscribe(self, ns, cb):
        pass

    def send(self, m):
        self.b.publish(m)

    def start(self):
        self.up = True
        self.b.ports.append(self)
        for f in list(self.filters):
            self._add(f)

    def stop(self):
        self.up = False

    @property
    def is_connected(self):
        return self.up


def _bus(broker, name):
    return ComposeIOBus(name, global_transport=Port(broker))


def _declare(bus, ns, *, command):
    nsobj = bus.register_namespace(ns, "json", scope=Scope.GLOBAL)
    if command:
        bus.declare_command(ns)
    return nsobj


# --------------------------------------------------------------------------- #
# 1. Publisher side: a command namespace leaves unretained.
# --------------------------------------------------------------------------- #
def test_a_command_namespace_is_not_retained_by_the_broker():
    br = Broker()
    pub = _bus(br, "pub")
    _declare(pub, CMD, command=True)
    _declare(pub, STATE_NS, command=False)
    pub.start(announce_time=False)
    pub.publish_state(CMD, {"job_id": "J1"}, source="pub")
    pub.publish_state(STATE_NS, {"state": "idle"}, source="pub")
    assert CMD not in br.retained, "the broker kept a command"
    # negative control: an ordinary STATE namespace is still retained
    assert STATE_NS in br.retained


# --------------------------------------------------------------------------- #
# 2. Receiver side: a retained delivery on a command namespace is not acted on,
#    even from a publisher that did not declare it.
# --------------------------------------------------------------------------- #
def _late_receiver(br, *, command):
    got: list = []
    rx = _bus(br, "rx")
    _declare(rx, CMD, command=command)
    _declare(rx, STATE_NS, command=False)
    rx.subscribe(CMD, lambda ns, v, old=None: got.append(("exact", v)))
    rx.subscribe_pattern("unit/*", lambda ns, v, old=None: got.append(("pattern", ns)))
    rx.start(announce_time=False)
    return rx, got


def test_a_retained_command_from_an_undeclaring_publisher_is_dropped_and_counted():
    br = Broker()
    pub = _bus(br, "pub")
    _declare(pub, CMD, command=False)            # the publisher forgot: it IS retained
    _declare(pub, STATE_NS, command=False)
    pub.start(announce_time=False)
    pub.publish_state(CMD, {"job_id": "J1"}, source="pub")
    pub.publish_state(STATE_NS, {"state": "idle"}, source="pub")
    assert CMD in br.retained                    # the premise: the broker holds it

    rx, got = _late_receiver(br, command=True)
    assert ("exact", {"job_id": "J1"}) not in got
    assert ("pattern", CMD) not in got, "a pattern subscriber acted on a retained command"
    # counted per DELIVERY: the broker sends the retained copy once per matching
    # subscription, and this receiver holds two (exact and pattern)
    assert rx.get_namespace(CMD).retained_dropped == 2
    # negative control: the retained ordinary STATE still reaches the late joiner
    assert ("pattern", STATE_NS) in got


def test_a_live_command_is_still_delivered():
    br = Broker()
    rx, got = _late_receiver(br, command=True)
    pub = _bus(br, "pub")
    _declare(pub, CMD, command=True)
    pub.start(announce_time=False)
    pub.publish_state(CMD, {"job_id": "J2"}, source="pub")
    assert ("exact", {"job_id": "J2"}) in got
    assert rx.get_namespace(CMD).retained_dropped == 0


def test_without_the_declaration_the_retained_command_is_delivered_control():
    """Negative control for the drop: the same sequence on an undeclared receiver delivers
    the retained copy, so the drop above is the declaration's doing and nothing else's."""
    br = Broker()
    pub = _bus(br, "pub")
    _declare(pub, CMD, command=False)
    pub.start(announce_time=False)
    pub.publish_state(CMD, {"job_id": "J1"}, source="pub")
    _rx, got = _late_receiver(br, command=False)
    assert ("exact", {"job_id": "J1"}) in got


# --------------------------------------------------------------------------- #
# 3. The real unit: print_services prints a job once across a restart.
# --------------------------------------------------------------------------- #
class _Paper:
    id = "hp"
    descriptor = {"id": "hp", "kind": "fake"}

    def __init__(self):
        self.jobs: list = []

    def submit(self, v, page_cap=None):
        self.jobs.append(v.get("job_id"))
        return {"job_id": v.get("job_id"), "status": "done"}

    def status(self):
        return {"state": "idle"}


@pytest.mark.parametrize("client_declares_command", [False, True],
                         ids=["client-forgot-to-declare", "client-declared"])
@pytest.mark.parametrize("ns", ["print_services/submit", "print_services/hp/submit"],
                         ids=["aggregate", "per-backend"])
def test_print_services_prints_one_job_once_across_a_restart(client_declares_command, ns):
    from print_services.plugin import PrintServicesPlugin
    paper, br = _Paper(), Broker()
    client = _bus(br, "client")
    _declare(client, ns, command=client_declares_command)
    client.start(announce_time=False)

    def life():
        host = _bus(br, "host")
        plugin = PrintServicesPlugin({"enable_elegoo_sdcp_backend": False},
                                     backends={"hp": paper})
        plugin.start(host)
        host.start(announce_time=False)
        return host, plugin

    host, plugin = life()
    client.publish_state(ns, {"backend_name": "hp", "job_id": "J1", "content": "x"},
                         source="client")
    assert paper.jobs == ["J1"], "the live submit was not printed (the instrument is blind)"
    plugin.stop()
    host.stop()

    host, plugin = life()
    try:
        assert paper.jobs == ["J1"], f"one print job printed {len(paper.jobs)} times"
    finally:
        plugin.stop()
        host.stop()


# --------------------------------------------------------------------------- #
# 4. The real transport: a command goes out retain=False and is not reasserted.
# --------------------------------------------------------------------------- #
paho = pytest.importorskip("paho.mqtt.client")
from composeio.transport_mqtt import MQTTTransport                      # noqa: E402


class _FakePaho:
    instances: list = []

    def __init__(self, client_id="", protocol=None, **kw):
        self.on_connect = self.on_connect_fail = None
        self.on_message = self.on_disconnect = None
        self.up = self.wants = False
        self.wire: list[dict] = []
        _FakePaho.instances.append(self)

    def username_pw_set(self, *a, **k): pass
    def will_set(self, *a, **k): pass
    def reconnect_delay_set(self, *a, **k): pass
    def connect_async(self, *a, **k): self.wants = True
    def loop_start(self): pass
    def loop_stop(self): pass
    def disconnect(self): self.wants = self.up = False
    def subscribe(self, *a, **k): pass
    def message_callback_add(self, *a, **k): pass

    def connect_now(self):
        self.up = True
        self.on_connect(self, None, {}, 0, None)

    def drop(self):
        self.up = False
        self.on_disconnect(self, None, 7, None)

    def publish(self, topic, payload=None, qos=0, retain=False, properties=None):
        if self.up:
            self.wire.append({"topic": topic, "retain": retain, "payload": payload})


def _msg(ns, *, retain=True):
    m = BusMessage(namespace=ns, value={"job_id": "J1"}, type=MessageType.STATE,
                   scope="global", source="pub", sequence=1)
    if not retain:
        m.retain = False
    return m


def test_the_mqtt_transport_sends_a_command_unretained_and_never_reasserts_it(monkeypatch):
    monkeypatch.setattr(paho, "Client", _FakePaho)
    _FakePaho.instances = []
    t = MQTTTransport(broker="broker.invalid", client_id="probe")
    t.start()
    c = _FakePaho.instances[-1]
    c.connect_now()
    t.send(_msg("unit/job/submit", retain=False))        # what the bus stamps for a command
    t.send(_msg("unit/job/status"))                       # an ordinary STATE
    by_topic = {w["topic"]: w for w in c.wire}
    cmd = next(w for tp, w in by_topic.items() if tp.endswith("unit/job/submit"))
    st = next(w for tp, w in by_topic.items() if tp.endswith("unit/job/status"))
    assert cmd["retain"] is False, "the transport retained a command"
    assert st["retain"] is True                           # negative control
    # a reconnect re-sends every retained STATE the transport cached: not the command
    c.wire.clear()
    c.drop()
    c.connect_now()
    again = [w["topic"] for w in c.wire]
    assert not any(tp.endswith("unit/job/submit") for tp in again), \
        "the transport re-sent a command on reconnect"
    assert any(tp.endswith("unit/job/status") for tp in again)   # control: state IS reasserted


def test_a_late_declaration_clears_the_transports_reconnect_reassert(monkeypatch):
    """A namespace published as STATE first and declared a command later must not be
    re-asserted, retained, at the next reconnect (the cache entry is evicted)."""
    monkeypatch.setattr(paho, "Client", _FakePaho)
    _FakePaho.instances = []
    t = MQTTTransport(broker="broker.invalid", client_id="late")
    bus = ComposeIOBus("late-bus", global_transport=t)
    bus.register_namespace("unit/job/submit", "json", scope=Scope.GLOBAL)
    bus.register_namespace("unit/job/status", "json", scope=Scope.GLOBAL)
    bus.start(announce_time=False)
    c = _FakePaho.instances[-1]
    c.connect_now()
    bus.publish_state("unit/job/submit", {"job_id": "J1"}, source="pub")
    bus.publish_state("unit/job/status", {"s": 1}, source="pub")
    assert any(w["topic"].endswith("unit/job/submit") and w["retain"] for w in c.wire)
    bus.declare_command("unit/job/submit")            # LATE
    c.wire.clear()
    c.drop()
    c.connect_now()
    again = [w["topic"] for w in c.wire if w["retain"]]
    assert not any(tp.endswith("unit/job/submit") for tp in again), \
        "a late-declared command was re-asserted retained on reconnect"
    assert any(tp.endswith("unit/job/status") for tp in again)      # control


# --------------------------------------------------------------------------- #
# 5. Every command consumer / publisher found in this repository DECLARES its
#    namespace: zero per-consumer replay code, the kernel does the rest.
# --------------------------------------------------------------------------- #
def test_the_fingerprint_binder_declares_every_command_namespace():
    from composeio.render.examples.fingerprint import binder as fpb
    bus = ComposeIOBus("binder-test")
    fpb.FingerprintCastingBinder(bus).wire()
    cmds = [getattr(fpb, n) for n in dir(fpb) if n.startswith("CMD_")]
    assert len(cmds) == 6
    for ns in cmds:
        assert bus.get_namespace(ns).command is True, ns


def test_the_fingerprint_binder_view_namespaces_stay_state_control():
    from composeio.render.examples.fingerprint import binder as fpb
    bus = ComposeIOBus("binder-test-2")
    b = fpb.FingerprintCastingBinder(bus)
    b.wire()
    assert bus.get_namespace(fpb.VIEW_STATUS).command is False


@pytest.mark.parametrize("modname,fn", [
    ("dsd_review", "_publish_intent_mqtt"),
    ("hookup_review", "_publish_intent_bus"),
    ("beepout_review", "_publish_intent_bus"),
])
def test_the_open_intent_publishers_declare_their_namespace_a_command(
        monkeypatch, modname, fn):
    import importlib
    from composeio import source_bus
    mod = importlib.import_module(f"composeio.decision_ops.{modname}")

    bus = ComposeIOBus(f"pub-{modname}")
    monkeypatch.setattr(source_bus, "acquire_bus", lambda *a, **k: bus)
    monkeypatch.setattr(source_bus, "reset_for_tests", lambda: None)
    getattr(mod, fn)("mqtt://127.0.0.1:1", {"path": "x"})
    assert bus.get_namespace(mod.INTENT_NS).command is True


def test_device_restart_is_built_unretained_and_the_control_state_still_is():
    from composeio import device_control as dc
    m = dc.restart_message("dev1", source="t")
    assert m.retain is False
    assert BusMessage(namespace="a", type=MessageType.STATE, value=1,
                      source="t").retain is True


def test_source_bus_declare_marks_the_intent_convention_a_command_and_nothing_else():
    from composeio import source_bus
    bus = ComposeIOBus("sb-declare")
    for ns in ("_app/doc/open", "_app/decisions/curate", "_app/console/c1/lifecycle"):
        source_bus.declare(bus, ns, scope=Scope.GLOBAL, source="t-decl")
        assert bus.get_namespace(ns).command is True, ns
    # control: the state namespaces beside them stay retained facts
    for ns in ("_app/console/c1/state", "_app/console/c1/registry", "_app/dsd/answered",
               "self/decisions", "unit/job/status"):
        source_bus.declare(bus, ns, scope=Scope.GLOBAL, source="t-decl")
        assert bus.get_namespace(ns).command is False, ns


def test_a_widget_publish_of_an_intent_declares_it_a_command_at_the_render_funnel():
    from types import SimpleNamespace
    from composeio.render.engine.runtime import RenderApp
    bus = ComposeIOBus("render-funnel")
    host = SimpleNamespace(bus=bus)
    RenderApp.publish(host, "_app/doc/open", "x.md", source="w")
    RenderApp.publish(host, "self/ordinary/state", 1, source="w")
    assert bus.get_namespace("_app/doc/open").command is True
    assert bus.get_namespace("self/ordinary/state").command is False


def test_the_hal_transactional_driver_declares_its_command_namespace():
    from types import SimpleNamespace
    from composeio.hal.drivers import Pn532Transactional
    bus = ComposeIOBus("hal")
    ctx = SimpleNamespace(bus=bus, register_ns=lambda n: bus.ensure_namespace(n))
    per = SimpleNamespace(id="nfc1", namespaces={"cmd": "nfc1/cmd", "status": "nfc1/status",
                                                 "result": "nfc1/result"})
    Pn532Transactional(per, ctx)
    assert bus.get_namespace("nfc1/cmd").command is True
    assert bus.get_namespace("nfc1/status").command is False        # control


def test_the_bus_storage_write_request_is_a_declared_command(tmp_path):
    from composeio.plugins.bus_storage import BusStoragePlugin, STORE_REQUEST_NS
    bus = ComposeIOBus("bus-storage")
    plugin = BusStoragePlugin({"data_dir": str(tmp_path)})
    plugin.start(bus)
    try:
        assert bus.get_namespace(STORE_REQUEST_NS).command is True
    finally:
        plugin.stop()


def test_the_fingerprint_manager_declares_the_enroll_commands_it_originates():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from composeio.plugins import fingerprint_manager as fm
    bus = ComposeIOBus("fp-manager")
    host = SimpleNamespace(_service=MagicMock(), _followed=set(), _bus=bus,
                           _record_ready=lambda *a, **k: None)
    fm.FingerprintManagerPlugin._follow(host, "dev1")
    topics = fm.topics
    assert bus.get_namespace(topics.enroll_cmd("dev1")).command is True
    assert bus.get_namespace(topics.enroll_cancel_cmd("dev1")).command is True
