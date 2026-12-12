"""Regression tests from an independent review of CMP-GATEWAY-IDENTITY (composeio
transports and composebus helpers), written from the specs. They are not locked."""

import json
import logging
import os
import threading
import time
from types import SimpleNamespace

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"

import pytest

import composeio
import composebus
from composebus.bus import ComposeIOBus
from composebus.transport import (
    BusMessage, MessageType, SeqChecker, gateway_id_for_app, is_relayed,
    with_gateway)
from composebus.transport_contract import (
    LinkDeclaration, TIME_RELATIONS, link_declaration)
from composebus.transport_local import LocalTransport
from composeio.peer.canbridge import CanBridge
from composeio.transport_can import CANTransport, _reset_loopbacks_for_tests
from composeio.transport_mqtt import MQTTTransport
from composeio.transport_uart import UARTTransport

STATE = MessageType.STATE
NAME = "throttle/left"


def test_imports_the_build_under_test():
    """Guard against another composebus or composeio shadowing the build under
    test. The original check read a worktree path; here composeio must be this tree's (CI
    installs it editable) and composebus must be the version this tree
    declares (CI installs it from this tree into a venv)."""
    import pathlib
    import re
    python_dir = pathlib.Path(__file__).resolve().parents[2]
    assert pathlib.Path(composeio.__file__).resolve().is_relative_to(python_dir), composeio.__file__
    toml = python_dir / "composebus" / "pyproject.toml"
    declared = re.search(r'^version = "([^"]+)"', toml.read_text(), re.M).group(1)
    assert composebus.__version__ == declared, (composebus.__file__, declared)


@pytest.fixture(autouse=True)
def _fresh_loopbacks():
    _reset_loopbacks_for_tests()
    yield
    _reset_loopbacks_for_tests()


def _can(**kw):
    kw.setdefault("channel", f"qa-{time.monotonic_ns()}"); kw.setdefault("backend", "loopback")
    return CANTransport(**kw)


def _builtins(allow=None):
    kw = {} if allow is None else {"actuation_allow": allow}
    out = [LocalTransport(**kw), MQTTTransport(broker="x.invalid", **kw),
           _can(**kw), UARTTransport(port="/dev/null", **kw)]
    return out


# --------------------------------------------------------------------------
# REQ-TRANSPORT-ACTUATION-ALLOW
# --------------------------------------------------------------------------

@pytest.mark.parametrize("n", ["*", NAME, "", "jumpdrive/relay", "a/b/c"])
def test_default_table_allows_nothing(n):
    for t in _builtins():
        assert t.allows(n) is False, type(t).__name__
        assert t.allows(n, peer_id="7") is False
        assert t.actuation_allow == ()


def test_table_is_read_at_each_call_and_replaced_whole():
    for t in _builtins(["throttle/*"]):
        assert t.allows(NAME) is True
        assert t.allows("throttle") is True  # 'p/*' matches p itself
        assert t.allows("throttlex/a") is False
        t.set_actuation_allow(["fx/882"])
        assert t.allows(NAME) is False and t.allows("fx/882") is True
        assert t.actuation_allow == ("fx/882",)
        with pytest.raises(AttributeError):
            t.actuation_allow = ("*",)


def test_table_not_aliased_to_callers_list():
    pats = ["throttle/left"]
    t = MQTTTransport(broker="x.invalid", actuation_allow=pats)
    pats.append("*")
    assert t.allows("fx/882") is False


def test_canbridge_has_the_table():
    # Both keywords belong to the bases (ActuationAllowMixin, Transport), and
    # CanBridge hands them on through **kwargs, so they are checked by building
    # one rather than by reading CanBridge's own signature.
    from composeio.peer import CanIdRegistry, MockCanBus
    bridge = CanBridge(CanIdRegistry(), MockCanBus(),
                       transport_id="cb-x", actuation_allow=[NAME])
    assert bridge.transport_id == "cb-x"
    assert bridge.actuation_allow == (NAME,)
    assert bridge.allows(NAME) is True
    assert CanBridge.kind == "canbridge"


# --------------------------------------------------------------------------
# REQ-ACTUATION-ALLOW-AT-ATTACH on the transports the locked test skips
# --------------------------------------------------------------------------

@pytest.mark.parametrize("factory,tid", [
    (lambda a: MQTTTransport(broker="x.invalid", actuation_allow=a), "mqtt"),
    (lambda a: UARTTransport(port="/dev/null", actuation_allow=a), "uart"),
    (lambda a: LocalTransport(transport_id="lt", actuation_allow=a), "lt"),
])
def test_wildcard_warning_at_attach(factory, tid, caplog):
    bus = ComposeIOBus(bus_id="w")
    bus.mark_protected("jumpdrive/relay")
    bus.mark_protected("jumpdrive")
    t = factory(["jumpdrive/*", "*", "jumpdrive/relay"])
    with caplog.at_level(logging.WARNING):
        bus.attach_connector(t, "global")
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
             and "jumpdrive" in r.getMessage()]
    # 2 wildcards x 2 protected names = 4; the exact pattern gives none.
    assert len(warns) == 4, warns
    assert all(tid in w for w in warns)
    assert t.actuation_allow == ("jumpdrive/*", "*", "jumpdrive/relay")
    assert tid in bus.attachments().transports


# --------------------------------------------------------------------------
# REQ-ARRIVED-VIA-ANNOTATION / REQ-RELAYED-DETERMINATION, through a real bus
# --------------------------------------------------------------------------

def test_can_frames_through_a_bus_stamp_and_relay():
    ch = f"qa-{time.monotonic_ns()}"
    rx = CANTransport(channel=ch, backend="loopback", node_id=3)
    rxb = CANTransport(channel=ch, backend="loopback", node_id=4, transport_id="can-b")
    bus = ComposeIOBus(bus_id="cbus")
    bus.attach_connector(rx, "global")
    bus.attach_connector(rxb, "global")
    seen = []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NAME else None)
    bus.subscribe(NAME, lambda *a: None)
    bus.start(announce_time=False)
    try:
        gw13 = CANTransport(channel=ch, backend="loopback", node_id=13, gateway=True)
        n11 = CANTransport(channel=ch, backend="loopback", node_id=11)
        gw13.start()
        n11.start()
        gw13.send(BusMessage(namespace=NAME, type=STATE, value=1))
        n11.send(BusMessage(namespace=NAME, type=STATE, value=2))
        got = sorted((m.arrived_via, m.via_gateway, is_relayed(m), m.value) for m in seen)
        assert ("can:13", True, True, 1) in got
        assert ("can-b:13", True, True, 1) in got
        assert ("can:11", False, False, 2) in got
        assert ("can-b:11", False, False, 2) in got
        assert all(m.gw == "" for m in seen)
    finally:
        bus.stop()


def test_can_present_at_never_crosses():
    ch = f"qa-{time.monotonic_ns()}"
    tx = CANTransport(channel=ch, backend="loopback", node_id=2)
    rx = CANTransport(channel=ch, backend="loopback", node_id=3)
    got = []
    rx.subscribe(NAME, got.append)
    rx.start()
    tx.start()
    tx.send(BusMessage(namespace=NAME, type=STATE, value=1, present_at=time.time() + 5))
    assert len(got) == 1 and got[0].present_at is None
    assert tx.profile.link.carries_present_at is False


def test_ordinary_can_node_refuses_every_relayed_form():
    ch = f"qa-{time.monotonic_ns()}"
    t = CANTransport(channel=ch, backend="loopback", node_id=3)
    rx = CANTransport(channel=ch, backend="loopback", node_id=4)
    got = []
    rx.subscribe(NAME, got.append)
    rx.start()
    t.start()
    t.send(BusMessage(namespace=NAME, type=STATE, value=1, gw="br1"))
    t.send(BusMessage(namespace=NAME, type=STATE, value=2, via_gateway=True))
    t.send(BusMessage(namespace=NAME, type=STATE, value=3, data={"relayed": True}))
    t.send(BusMessage(namespace=NAME, type=STATE, value=4))
    assert [m.value for m in got] == [4]
    assert t.relayed_send_refused == 3


def test_gateway_hears_its_own_id_on_loopback():
    ch = f"qa-{time.monotonic_ns()}"
    other = CANTransport(channel=ch, backend="loopback", node_id=13)
    other.start()
    gw = CANTransport(channel=ch, backend="loopback", node_id=13, gateway=True)
    stop = threading.Event()

    def chatter():
        while not stop.is_set():
            other.send(BusMessage(namespace="fx/1", type=STATE, value=1))
            time.sleep(0.02)

    th = threading.Thread(target=chatter)
    th.start()
    try:
        with pytest.raises(Exception) as ei:
            gw.start()
        assert "13" in str(ei.value)
    finally:
        stop.set()
        th.join()


def test_hash_collision_subscribe_then_send():
    ch = f"qa-{time.monotonic_ns()}"
    t = CANTransport(channel=ch, backend="loopback", node_id=3)
    rx = CANTransport(channel=ch, backend="loopback", node_id=4)
    got = []
    rx.subscribe("fx/882", got.append)
    rx.start()
    t.start()
    t.subscribe("fx/882", lambda m: None)
    t.send(BusMessage(namespace="fx/5460", type=STATE, value=1))
    t.send(BusMessage(namespace="fx/882", type=STATE, value=2))
    assert t.hash_collisions == 1
    assert [m.value for m in got] == [2]
    # subscribing the colliding name is refused too
    t.subscribe("fx/5460", lambda m: None)
    assert t.hash_collisions == 2


def test_oversize_refused_does_not_claim_the_hash():
    """REQ-CAN-OVERSIZE-STATE / -HASH-COLLISION-SEND: a refused oversize message
    sends nothing. Does it still claim its name's hash, so that a later
    colliding name (which could have been sent) is refused?"""
    ch = f"qa-{time.monotonic_ns()}"
    t = CANTransport(channel=ch, backend="loopback", node_id=3)
    t.start()
    t.send(BusMessage(namespace="fx/882", type=STATE, value="x" * 40))
    assert t.oversize_refused == 1
    t.send(BusMessage(namespace="fx/5460", type=STATE, value=1))
    assert t.hash_collisions == 0, "an unsent oversize message holds the hash"


def test_can_priority_follows_last_on_attach_bus():
    from composebus.transport import PRIORITY_BULK, PRIORITY_LIVE_CONTROL
    from composeio.transport_can import decode_arbitration_id
    b1, b2 = ComposeIOBus(bus_id="b1"), ComposeIOBus(bus_id="b2")
    b1.register_namespace_priority("boat1/throttle/x", PRIORITY_LIVE_CONTROL)
    b2.register_namespace_priority("boat1/throttle/x", PRIORITY_BULK)
    t = _can(node_id=3)
    b1.attach_connector(t, "global")
    p1 = t._priority(BusMessage(namespace="boat1/throttle/x", type=STATE, value=1))
    b2.attach_connector(t, "global")
    p2 = t._priority(BusMessage(namespace="boat1/throttle/x", type=STATE, value=1))
    assert (p1, p2) == (PRIORITY_LIVE_CONTROL, PRIORITY_BULK)


# --------------------------------------------------------------------------
# MQTT receive path: malformed, present_at, arrived_via through the bus
# --------------------------------------------------------------------------

def _mq(t, payload):
    t._on_message(None, None, SimpleNamespace(
        topic=f"composeio/{payload['ns']}", payload=json.dumps(payload).encode(),
        retain=False, properties=None))


def test_mqtt_through_a_started_bus():
    t = MQTTTransport(broker="x.invalid")
    bus = ComposeIOBus(bus_id="mq")
    bus.attach_connector(t, "global")
    seen = []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NAME else None)
    vals = []
    bus.subscribe(NAME, lambda n, new, old: vals.append(new))
    bus._started = True  # wire without a real broker connect
    bus._wire_transport_incoming(t)
    valid = BusMessage(namespace=NAME, type=STATE, value=1, source="far",
                       scope="global", sequence=3).to_json()
    for bad in (dict(valid, gw=7), dict(valid, gw="UPPER"), dict(valid, ttl_ms=1.5),
                dict(valid, ttl_ms=True), dict(valid, present_at=float("inf")),
                dict(valid, present_at=True)):
        try:
            _mq(t, bad)
        except Exception:
            pass
    assert t.malformed == 6
    assert seen == [] and vals == []
    _mq(t, dict(valid, present_at=1000.5, val=2))
    _mq(t, dict(valid, val=3, seq=4))
    assert [m.value for m in seen] == [2, 3]
    assert all(m.arrived_via == "mqtt" for m in seen)
    assert all(m.present_at is None for m in seen)
    assert t.present_at_degraded == 1


def test_uart_arrival_detail_is_port():
    t = UARTTransport(port="socket://host:5000")
    bus = ComposeIOBus(bus_id="u")
    bus.attach_connector(t, "global")
    seen = []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NAME else None)
    bus._started = True
    bus._wire_transport_incoming(t)
    t._dispatch(BusMessage(namespace=NAME, type=STATE, value=1))
    assert [m.arrived_via for m in seen] == ["uart:socket://host:5000"]


# --------------------------------------------------------------------------
# Link declaration and helpers
# --------------------------------------------------------------------------

def test_time_relations_and_link_of_a_duck():
    assert TIME_RELATIONS == ("shared", "independent")

    class Duck:
        pass

    assert link_declaration(Duck()).unknown_fields() == tuple(
        f for f in LinkDeclaration.__dataclass_fields__)


def test_guarantees_unknown_name_raises_and_frozen():
    d = LinkDeclaration(lossy=False, carried_kinds=["state"])
    assert isinstance(d.carried_kinds, frozenset)
    with pytest.raises(ValueError):
        d.guarantees("provenance")
    with pytest.raises(Exception):
        d.lossy = True


def test_with_gateway_copies_one_level_only_and_never_mutates():
    inner = {"k": 1}
    m = BusMessage(namespace=NAME, type=STATE, value=1, source="fx-node",
                   sequence=41, data={"inner": inner}, ttl_ms=350,
                   present_at=1000.0)
    out = with_gateway(with_gateway(m, "br1"), "br2")
    out.data["new"] = 1
    assert "new" not in m.data and m.gw == ""
    assert (out.sequence, out.source, out.ttl_ms, out.present_at) == (41, "fx-node", 350, 1000.0)
    assert out.to_json().get("gw") == "br2"
    with pytest.raises(ValueError):
        with_gateway(m, "")


def test_gateway_id_for_app_rules():
    assert gateway_id_for_app("throttle_panel") == "throt175"
    assert gateway_id_for_app("ABCDEFGH") == "abcdefgh"
    with pytest.raises(ValueError):
        gateway_id_for_app("!!!")


def test_seq_checker_kinds_and_plain_unsigned():
    c = SeqChecker()
    assert c.observe("s", "n", 5, kind="state") == ("unchecked", 0)
    assert c.observe("s", "n", 5, kind=MessageType.EVENT) == ("first", 0)
    assert c.observe("s", "n", 5, kind="command") == ("duplicate", 0)
    assert c.observe("s", "n", 9)[0] == "gap" and c.observe("s", "n", 9 + 2**31)[0] == "gap"
    assert c.observe("s", "n", 9) == ("reordered", 0)  # back exactly 2^31
    assert c.observe("s", "n", 8) == ("restart", 0)


def test_plugin_child_frames_enter_the_host_bus_stamped():
    """REQ-BUS-ARRIVAL-STAMP st.4 says what the plug-in child bridge delivers
    is stamped. The host relays a child's frame with apply_to_bus."""
    from compose_plugins.runner import apply_to_bus
    bus = ComposeIOBus(bus_id="host")
    seen = []
    bus.on_message(lambda m: seen.append(m) if m.namespace == NAME else None)
    bus.start(announce_time=False)
    try:
        apply_to_bus(bus, BusMessage(namespace=NAME, type=STATE, value=1), "plugin:x")
        assert [m.arrived_via for m in seen] != [""], "child frame arrives native"
    finally:
        bus.stop()
