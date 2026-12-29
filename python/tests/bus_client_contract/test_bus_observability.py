"""Spec 109: internal bus, uplink, constants, counters, health, logs and the transport seam."""
from __future__ import annotations

import re

import pytest

from . import surface
from . import test_liveness as live
from . import test_publish as publish
from . import test_subscribe as subscribe
from .conftest import Rig
from ._rig import FakeClock, FakeTransport, event, state


def run_internal_bus(rig):
    clock = FakeClock()
    transport = rig.make_transport(clock)
    c, t, k = rig.client(clock=clock, transport=transport)      # never started: nothing connected
    one, two = [], []
    for seen in (one, two):
        surface.internal_subscribe(c, "ib/s", seen.append)
        surface.internal_subscribe(c, "ib/e", seen.append)
    surface.internal_publish(c, "ib/s", 1)
    surface.internal_publish_event(c, "ib/e", "go", {"n": 1})
    surface.internal_publish_event(c, "ib/e", "go", {"n": 2})
    k.advance(0)
    for seen in (one, two):
        assert [surface.field(m, "val") for m in seen if surface.field(m, "type") == "state"] == [1]
        assert [surface.field(m, "data")["n"] for m in seen
                if surface.field(m, "type") == "event"] == [1, 2]
    assert t.sent == [] and t.attempts == []


def run_internal_bus_connected(rig):
    """With a transport connected, nothing published on the internal bus (and not exported)
    reaches it: neither a state nor an event."""
    c, t, k = rig.started("ib-2")
    got = []
    surface.internal_subscribe(c, "ib/s2", got.append)
    surface.internal_subscribe(c, "ib/e2", got.append)
    surface.internal_publish(c, "ib/s2", 1)
    surface.internal_publish_event(c, "ib/e2", "go", {"n": 1})
    k.advance(5)
    assert len(got) == 2
    assert not [s for s in t.sent if s.env["ns"].startswith("ib/")]


def test_scen_bcc_internal_bus(rig):
    run_internal_bus(rig)
    run_internal_bus_connected(rig)


def run_uplink_export(rig):
    c, t, k = rig.started(export=["a"])
    with pytest.raises(ValueError):
        c.export("a/_fresh")
    for name in ("a", "b", "a/_fresh"):
        surface.internal_publish(c, name, 1)
    k.advance(0)
    assert [s.env["ns"] for s in t.sent if s.env["ns"] in ("a", "b", "a/_fresh")] == ["a"]

    other, ot, ok = rig.started("app-2", **{"import": ["a"]})
    got = []
    for name in ("a", "b"):
        surface.internal_subscribe(other, name, lambda m: got.append(surface.field(m, "ns")))
    ot.deliver(state("a", 1, src="app-1"))
    ot.deliver(state("b", 1, src="app-1"))
    ok.advance(0)
    assert got == ["a"]


def test_scen_bcc_uplink_export(rig):
    run_uplink_export(rig)


def run_uplink_provenance(rig):
    clock = FakeClock()
    transport = rig.make_transport(clock)
    transport.transport_id = "uart:0"
    c, t, k = rig.started(clock=clock, transport=transport, export=["pv/in", "pv/own"],
                          **{"import": ["pv/in"]})
    got = []

    def cross(message):
        got.append(surface.field(message, "arrived_via"))
        if len(got) == 1:
            surface.forward(c, message)

    surface.internal_subscribe(c, "pv/in", cross)
    t.deliver(state("pv/in", 1))
    surface.internal_publish(c, "pv/own", 1)
    k.advance(0)
    assert got and set(got) == {"uart:0"}
    assert t.named("pv/in")[-1].env["arrived_via"] == "uart:0"
    assert t.named("pv/own")[-1].env.get("arrived_via") is None


def test_scen_bcc_uplink_provenance(rig):
    run_uplink_provenance(rig)


def test_scen_bcc_capacity_stated(rig):
    c, t, k = rig.started(publish_limit_bytes=256, subscription_capacity=24)
    h = c.health()
    assert h["publish_limit_bytes"] == 256 and h["subscription_capacity"] == 24
    assert h["receive_limit_bytes"] >= 512 and h["held_queue_max"] >= 64


#: CFG-BCC-LIMITS, the rows a behaviour in the Python scope uses: not the ten x-control-rows, and
#: not L-FULL-ANNOUNCE (REQ-BCC-ANNOUNCE-STATES is cpp).  The spec is not in this repository.
LIMIT_TABLE = {
    "L-CLIENT-ID-MAX": 31, "L-NAME-MAX": 95, "L-EVT-TAG-MAX": 23, "L-JSON-DEPTH": 8,
    "L-PUBLISH-MIN": 256, "L-RECEIVE-MIN": 512, "L-SUBS-MIN": 24, "L-KEEPALIVE": 30,
    "L-BACKOFF-MIN": 1, "L-BACKOFF-MAX": 30, "L-HELD-MAX": 64, "L-STOP-FLUSH": 10,
    "L-DEFAULT-PORT": 1883, "L-HEARTBEAT-INTERVAL": 5, "L-LIVENESS-MULT": 3,
    "L-STALENESS-FLOOR": 0.1, "L-HEALTH-PERIOD": 60, "L-RETAINED-EXPIRY-DEFAULT": 86400,
    "L-REFUSAL-LOG": 10, "L-LIVENESS-FIRST-MULT": 6,
}
CODE_TABLE = {
    "CT-STATE": 0, "CT-EVENT": 1, "CT-CONFIG-PUSH": 2, "CT-CONFIG-REQUEST": 3, "CT-HEARTBEAT": 4,
    "CT-DISCOVERY": 5, "CT-TIME-SYNC": 6, "CT-BINDING": 7, "CT-ACK": 8, "CT-LOG-ENTRY": 9,
    "CT-RESERVED": (10, 11, 12, 13, 14, 15), "CS-LOCAL": 0, "CS-GLOBAL": 1, "CS-REMOTE": 2,
    "CS-AUTO": 3, "CV-UNKNOWN": 0xFD, "CV-INT32": 0xFE, "CV-FLOAT32": 0xFF,
    "CK-STATE": "CK-STATE", "CK-EVENT": "CK-EVENT", "CK-COMMAND": "CK-COMMAND", "CK-LOG": "CK-LOG",
    "CK-ACK": "CK-ACK",
}


def _differences(table, carried):
    return sorted(row for row, want in table.items() if row not in carried or carried[row] != want)


def test_scen_bcc_constants_from_table():
    assert (len(LIMIT_TABLE), len(CODE_TABLE)) == (20, 23)
    planted = dict(LIMIT_TABLE, **{"L-NAME-MAX": 96})
    assert _differences(LIMIT_TABLE, planted) == ["L-NAME-MAX"], "the comparison is blind"
    assert _differences(LIMIT_TABLE, surface.limits()) == []
    assert _differences(CODE_TABLE, surface.wire_codes()) == []


DRIVEN = ("send_refused_name", "send_refused_size", "send_refused_nonfinite", "send_refused_type",
          "send_dropped_down", "held_shed", "connects", "connect_failures", "received",
          "recv_dropped_size", "recv_dropped_malformed", "recv_dropped_no_val",
          "recv_dropped_unknown_type", "events_dropped", "coalesced", "subscribe_refused", "sent",
          "recv_duplicate")
NOT_DRIVEN = ("retained_command_dropped", "config_fetch_failed", "actuation_refused",
              "command_ignored", "control_refused", "membrane_refused")


def _receive_counters(fresh, moved):
    """run_counters' sent, received and receive-side drops, each on its own drive."""
    c, t, _ = fresh()
    moved(c, lambda: c.publish_state("c/ok", 1), "sent")
    moved(c, lambda: t.deliver(state("c/v", 1)), "received")
    for counter, raw in (("recv_dropped_malformed", b"{not json"),
                         ("recv_dropped_no_val", b'{"ns":"c/v"}'),
                         ("recv_dropped_unknown_type", b'{"ns":"c/v","type":"zzz","val":1}')):
        moved(c, lambda: t.deliver(ns="c/v", raw=raw), counter)
    copied = state("c/v", 9)
    moved(c, lambda: t.deliver(copied), "received")
    moved(c, lambda: t.deliver(copied), "recv_duplicate")
    c, t, _ = fresh(receive_limit_bytes=512)
    moved(c, lambda: t.deliver(state("c/v", "x" * 600)), "recv_dropped_size")


def run_counters(rig):
    """One fresh client per counter.  A drive may also move `sent`/`received` (the client's own
    publishes and the message it was handed); nothing else may move."""
    numbers = iter(range(1000))

    def fresh(**options):
        c, t, k = rig.started(f"cnt-{next(numbers)}", **options)
        got = []
        c.subscribe("c/v", got.append)
        return c, t, k

    def moved(c, action, counter, also=()):
        before = c.counters()
        action()
        after = c.counters()
        delta = {n: after[n] - before[n] for n in after if after[n] != before[n]}
        assert delta.pop(counter, 0) == 1, (counter, delta)
        assert not set(delta) - set(also), (counter, delta)

    c, t, k = rig.client("cnt-zero")
    assert set(DRIVEN) | set(NOT_DRIVEN) <= set(c.counters())
    assert set(c.counters().values()) == {0}

    for counter, call in (
            ("send_refused_name", lambda c: c.publish_state("a/#", 1)),
            ("send_refused_size", lambda c: c.publish_state("c/big", "x" * 400)),
            ("send_refused_nonfinite", lambda c: c.publish_state("c/nan", float("nan"))),
            ("send_refused_type", lambda c: c.publish_event("c/e", "", {})),
            ("subscribe_refused", lambda c: c.subscribe("a/#", lambda m: None))):
        c, t, k = fresh(publish_limit_bytes=256)
        moved(c, lambda: call(c), counter)
        first = c.counters()[counter]
        call(c)
        assert c.counters()[counter] == first + 1, "a repeat makes it one more"

    _receive_counters(fresh, moved)

    c, t, k = rig.client("cnt-conn")
    t.refuse_next = 1

    def connect():
        c.start()
        k.advance(2)

    before = c.counters()
    connect()
    after = c.counters()
    assert (after["connects"] - before["connects"],
            after["connect_failures"] - before["connect_failures"]) == (1, 1)

    c, t, k = fresh()
    t.refuse_all = True
    t.set_link(False)
    moved(c, lambda: k.advance(5), "send_dropped_down", also=("connect_failures",))
    for i in range(64):
        c.publish_state(f"c/h{i}", i)
    moved(c, lambda: c.publish_state("c/h64", 1), "held_shed", also=("sent",))

    c, t, k = fresh(manual_delivery=True, event_buffer=1)
    t.deliver(event("c/v", "a", {}))
    moved(c, lambda: (t.deliver(event("c/v", "b", {})), surface.drain(c)), "events_dropped",
          also=("received",))
    c, t, k = fresh(manual_delivery=True)
    t.deliver(state("c/v", 1))
    moved(c, lambda: (t.deliver(state("c/v", 2)), surface.drain(c)), "coalesced", also=("received",))
    assert all(c.counters()[n] == 0 for n in NOT_DRIVEN)


def test_scen_bcc_counters(rig):
    run_counters(rig)


def run_health_state(rig):
    c, t, k = rig.started()
    k.advance_to(10)
    t.refuse_all = True
    t.set_link(False)
    k.advance_to(40)
    t.refuse_all = False
    while not t.up and k.now() < 80:
        k.advance(0.5)
    assert t.up
    regained = k.now()
    k.advance_to(regained + 61)
    healths = t.named("_device/app-1/health")
    assert [h.t for h in healths] == pytest.approx([0, regained, regained + 60], abs=0.5)
    for h in healths:
        assert h.retain and h.env["type"] == "state" and h.env["val"]["online"] is True
        assert "exp" not in h.env, "the health state carries no expiry (NS-DEVICE-ID-HEALTH)"
        assert {"link_state", "publish_limit_bytes", "receive_limit_bytes", "subscription_capacity",
                "held_queue_max", "pattern_subscriptions", "counters"} <= set(h.env["val"])
    assert healths[1].env["val"]["link_state"] == "ok"
    assert healths[1].env["val"]["counters"]["connect_failures"] >= 1


def test_scen_bcc_health_state(rig):
    run_health_state(rig)


def test_scen_bcc_log_thinning(rig, caplog):
    c, t, k = rig.started()
    written = []                    # (clock time, refusals so far, line)
    done = [0]

    class Lines(__import__("logging").Handler):
        def emit(self, record):
            text = record.getMessage()
            if "refus" in text.lower():
                written.append((k.now(), done[0], text))

    import logging
    handler = Lines()
    root = logging.getLogger()
    root.addHandler(handler)
    before = c.counters()["send_refused_name"]

    def refuse(n):
        for _ in range(n):
            done[0] += 1
            c.publish_state("a/#", 1)

    try:
        with caplog.at_level("DEBUG"):
            refuse(1)
            for _ in range(9):
                k.advance(1)
                refuse(28 if _ < 6 else 27)
            k.advance(2)
            for _ in range(9):
                refuse(27 if _ < 8 else 500 - 1 - done[0])
                k.advance(1 if _ < 8 else 0)
            k.advance_to(24)
            refuse(1)
            k.advance_to(25)
    finally:
        root.removeHandler(handler)
    assert done[0] == 500
    assert c.counters()["send_refused_name"] - before == 500
    assert 2 <= len(written) <= 3, written
    assert all(b[0] - a[0] >= 10 - 1e-6 for a, b in zip(written, written[1:])), written
    at, total, line = written[-1]
    # The last line states the running total at the moment it was written.
    assert str(total) in re.findall(r"\d+", line), (total, line)


class _SecondTransport(FakeTransport):
    """Differs from the in-memory transport in its declaration and nothing else."""
    DECLARATION = {"max-payload-bytes": 4096, "carried-kinds": ["CK-STATE", "CK-EVENT"]}


#: The scenarios of this suite that run over IF-BCC-TRANSPORT and whose requirement has no
#: x-limit-rows.  The wire scenarios are MQTT by construction and cannot be re-run here.
SEAM_SCENARIOS = (
    publish.run_scope_on_publish, publish.run_seq, publish.run_ts, subscribe.run_receive_types,
    subscribe.run_delivery_state, subscribe.run_envelope_read, live.run_heartbeat_body,
    live.run_beat_sequence, live.run_death_notice, live.run_verdict_state, live.run_verdict_set,
    live.run_legacy_beat_read, live.run_name_node, live.run_suspension, run_internal_bus,
    run_uplink_export, run_uplink_provenance,
)


def test_scen_bcc_transport_seam():
    results = {}
    for transport in (FakeTransport, _SecondTransport):
        for scenario in SEAM_SCENARIOS:
            rig = Rig(transport)
            try:
                scenario(rig)
                results[transport, scenario.__name__] = "pass"
            except Exception as error:          # collected, so both sides are compared
                results[transport, scenario.__name__] = f"{type(error).__name__}: {error}"[:200]
            finally:
                rig.close()
    assert results and set(results.values()) == {"pass"}, {
        (t.__name__, n): r for (t, n), r in results.items() if r != "pass"}


class _Planted:
    def __init__(self, declaration):
        self._declaration = declaration

    def declaration(self):
        return dict(self._declaration)


KINDS = ("CK-STATE", "CK-EVENT", "CK-COMMAND", "CK-LOG", "CK-ACK")


def test_scen_bcc_link_declaration():
    # What the LINK- nodes of spec 109 and 111 list (the inter-process size is `unknown` there).
    shipped = {"mqtt": (268435455, set(KINDS)), "can": (8, set(KINDS) - {"CK-LOG"}),
               "uart": (252, set(KINDS) - {"CK-LOG"}), "ipc": (None, set(KINDS))}
    for kind, (size, carried) in shipped.items():
        transport = surface.shipped_transport(kind)
        declared = transport.declaration()
        assert set(declared["carried-kinds"]) == carried, kind
        if size is None:
            # LINK-BCC-IPC (spec 111) says `unknown`; whether that names a size is open (report).
            assert "max-payload-bytes" in declared, kind
            continue
        assert declared["max-payload-bytes"] == size, kind
        for k in carried:
            assert surface.carry_over_link(transport, k) is None, (kind, k)

    no_kinds, nothing = _Planted({"max-payload-bytes": 100}), _Planted({})
    both = _Planted({"max-payload-bytes": 100, "carried-kinds": ["CK-STATE"]})
    for k in KINDS:
        refusal = surface.carry_over_link(no_kinds, k)
        assert refusal and "carried-kinds" in refusal and "max-payload-bytes" not in refusal
        refusal = surface.carry_over_link(nothing, k)
        assert refusal and "carried-kinds" in refusal and "max-payload-bytes" in refusal
    assert surface.carry_over_link(both, "CK-STATE") is None
    assert surface.carry_over_link(both, "CK-EVENT")


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="not met in substance: composeio's MQTTTransport and UARTTransport "
                   "declare no carried kinds, and UARTTransport no size by default (spec line "
                   "2208: a shipped link with an undeclared field fails the duty)")
def test_scen_bcc_link_declaration__shipped_transports():
    from composeio.transport_mqtt import MQTTTransport
    from composeio.transport_uart import UARTTransport
    links = {"mqtt": MQTTTransport(broker="127.0.0.1", port=1).profile.link,
             "uart": UARTTransport(port="/dev/null-not-opened").profile.link}
    undeclared = {kind: [f for f in ("max_payload_bytes", "carried_kinds")
                         if getattr(link, f) is None] for kind, link in links.items()}
    assert undeclared == {"mqtt": [], "uart": []}, undeclared
