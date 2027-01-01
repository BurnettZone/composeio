"""Spec 109: publish."""
from __future__ import annotations

import json
import math
import struct

import pytest

from . import surface
from ._rig import FakeClock, FakeTransport, wait_until


def _one(wire, name):
    wait_until(lambda: wire.proxy.publishes(name), what=f"a publish on {name}")
    return wire.proxy.publishes(name)


def _body(packet):
    return json.loads(packet["payload"])


def _marker(wire, client):
    """Publish a last message and wait for it: everything accepted before it is on the wire."""
    client.publish_state("zz/marker", 1)
    _one(wire, "zz/marker")


def test_scen_bcc_publish_state(wire):
    c = wire.started("app-1")
    before = c.counters()["sent"]
    assert surface.accepted(c.publish_state("office_lights", 1))
    assert c.counters()["sent"] - before == 1
    assert not surface.accepted(c.publish_state("bad/#", 1))
    assert c.counters()["sent"] - before == 1
    _marker(wire, c)
    (packet,) = wire.proxy.publishes("office_lights")
    assert packet["topic"] == "composeio/global/office_lights"
    assert (packet["retain"], packet["qos"]) == (True, 1)
    assert (_body(packet)["type"], _body(packet)["src"]) == ("state", "app-1")


def test_scen_bcc_publish_event(wire):
    c = wire.started("app-1")
    before = c.counters()["send_refused_type"]
    assert surface.accepted(c.publish_event("ev/a", "jump", {"n": 3}))
    assert not surface.accepted(c.publish_event("ev/long", "j" * 24, {}))
    assert not surface.accepted(c.publish_event("ev/data", "jump", 5))
    assert c.counters()["send_refused_type"] - before == 2
    _marker(wire, c)
    (packet,) = wire.proxy.publishes("ev/a")
    body = _body(packet)
    assert (packet["retain"], packet["qos"], body["type"], body["evt"]) == (False, 0, "event", "jump")
    assert body["data"] == {"n": 3}
    assert not wire.proxy.publishes("ev/long") and not wire.proxy.publishes("ev/data")


def _three_types(wire):
    c = wire.started("app-1")
    c.publish_state("t/state", 1)
    c.publish_event("t/event", "go", {})
    _marker(wire, c)
    (s,), (e,) = _one(wire, "t/state"), _one(wire, "t/event")
    h = _one(wire, "_device/app-1/heartbeat")[0]
    return c, s, e, h


def test_scen_bcc_retain_by_type(wire):
    c, s, e, h = _three_types(wire)
    assert (s["retain"], e["retain"], h["retain"]) == (True, False, False)
    before = c.counters()["send_refused_type"]
    assert not surface.accepted(surface.publish_event_retained(c, "t/kept", "go", {}))
    assert c.counters()["send_refused_type"] - before == 1
    c.publish_state("zz/marker2", 1)
    _one(wire, "zz/marker2")
    assert not wire.proxy.publishes("t/kept")


def test_scen_bcc_qos_by_type(wire):
    _, s, e, h = _three_types(wire)
    assert (s["qos"], e["qos"], h["qos"]) == (1, 0, 0)


def run_text_not_utf8(rig):
    """A text that is not well-formed UTF-8 (a lone surrogate), as a value, a key or a tag, is
    refused and counted in `send_refused_type`; nothing raises and nothing is sent."""
    c, t, k = rig.started("vf-utf8")
    before = c.counters()["send_refused_type"]
    for publish in (lambda: c.publish_state("vf/s", "\ud800"),
                    lambda: c.publish_state("vf/k", {"\udfff": 1}),
                    lambda: c.publish_state("vf/n", [["ok", "\ud83d"]]),
                    lambda: c.publish_event("vf/e", "\ud800", {}),
                    lambda: c.publish_event("vf/d", "go", {"a": "\ud800"})):
        assert not surface.accepted(publish())
    assert c.counters()["send_refused_type"] - before == 5
    assert not [s for s in t.sent if s.env["ns"].startswith("vf/")]


def test_scen_bcc_value_forms(wire, rig):
    run_text_not_utf8(rig)
    c = wire.started("app-1")
    values = [1.5, "on", True, None, {"a": [1, 2]}]
    before = c.counters()["send_refused_type"]
    for i, value in enumerate(values):
        assert surface.accepted(c.publish_state(f"vf/{i}", value))
    deep = 1
    for _ in range(9):
        deep = [deep]
    assert not surface.accepted(c.publish_state("vf/deep", deep))
    assert c.counters()["send_refused_type"] - before == 1
    _marker(wire, c)
    for i, value in enumerate(values):
        body = _body(_one(wire, f"vf/{i}")[0])
        assert "val" in body and body["val"] == value and type(body["val"]) is type(value)
    assert not wire.proxy.publishes("vf/deep")


def test_scen_bcc_non_finite_number(wire):
    c = wire.started("app-1")
    before = c.counters()["send_refused_nonfinite"]
    assert not surface.accepted(c.publish_state("nf/nan", math.nan))
    assert not surface.accepted(c.publish_state("nf/inf", math.inf))
    assert c.counters()["send_refused_nonfinite"] - before == 2
    assert surface.accepted(c.publish_state("nf/ok", 3.0))
    _marker(wire, c)
    assert _body(_one(wire, "nf/ok")[0])["val"] == 3.0
    for packet in wire.proxy.publishes():
        assert b"NaN" not in packet["payload"] and b"Infinity" not in packet["payload"]


def test_scen_bcc_name_limit(wire):
    c = wire.started("app-1")
    good = "n/" + "x" * 93
    refused = ["n/" + "y" * 94, "a/+/b", "a/#", "a*", "", "n/" + "z" * 118]
    before = c.counters()["send_refused_name"]
    assert surface.accepted(c.publish_state(good, 1))
    for name in refused:
        assert not surface.accepted(c.publish_state(name, 1)), name
    assert c.counters()["send_refused_name"] - before == 6
    _marker(wire, c)
    _one(wire, good)
    names = [p["topic"].split("/", 2)[-1] for p in wire.proxy.publishes()]
    own = [n for n in names if not n.startswith(("_device/", "zz/")) and n != good]
    assert own == [], f"something was recorded for a refused name: {own}"


def test_scen_bcc_size_limit(wire):
    # A clock with no wall time, so no `ts` whose width varies.
    c = wire.started("app-1", publish_limit_bytes=256, clock=FakeClock())

    def publish(name, pad):
        result = c.publish_state(name, "x" * pad)
        if not surface.accepted(result):
            return None
        return _one(wire, name)[0]["payload"]

    pad, payload = 1, None
    for attempt in range(4):
        payload = publish(f"size/{attempt}", pad)
        assert payload is not None
        if len(payload) == 256:
            break
        pad += 256 - len(payload)
    assert len(payload) == 256
    assert json.loads(payload)["val"] == "x" * pad
    before = c.counters()["send_refused_size"]
    assert publish("size/9", pad + 1) is None
    assert c.counters()["send_refused_size"] - before == 1
    _marker(wire, c)
    assert not wire.proxy.publishes("size/9")


def run_scope_on_publish(rig):
    names = {"sc/l": "local", "sc/g": "global", "sc/r": "remote", "sc/a": "auto"}
    c, t, k = rig.started(export=list(names))
    seen = []
    for name, scope in names.items():
        c.set_scope(name, scope)
        surface.internal_subscribe(c, name, lambda m: seen.append(surface.field(m, "ns")))
        c.publish_state(name, 1)
    k.advance(0)
    assert sorted(seen) == sorted(names)
    out = {s.env["ns"]: s.env["scope"] for s in t.sent if s.env["ns"].startswith("sc/")}
    assert out == {"sc/g": "global", "sc/r": "remote", "sc/a": "global"}


def test_scen_bcc_scope_on_publish(rig):
    run_scope_on_publish(rig)


def run_seq(rig):
    def run():
        c, t, k = rig.started()
        c.publish_state("sq/a", 1)
        c.publish_state("sq/b", 2)
        assert not surface.accepted(c.publish_state("sq/#", 0))
        c.publish_state("sq/c", 3)
        mine = [t.named(n)[0].env["seq"] for n in ("sq/a", "sq/b", "sq/c")]
        assert mine == [mine[0], mine[0] + 1, mine[0] + 2]
        every = [s.env["seq"] for s in t.sent]
        assert 0 not in every and min(every) == 1
        c.stop()

    run()
    run()


def run_seq_restart_of_one_client(rig):
    """The same client stopped and started again numbers from 1 again; a message published
    before the first start keeps its number, and no number is used twice in a run."""
    c, t, k = rig.client("seq-1")
    c.publish_state("sq/early", 1)
    c.start()
    k.advance(0)
    c.publish_state("sq/late", 1)
    first = [s.env["seq"] for s in t.sent]
    assert sorted(first) == list(range(1, len(first) + 1)), first
    assert t.named("sq/early")[0].env["seq"] == 1
    c.stop()
    mark = len(t.sent)
    c.start()
    k.advance(0)
    c.publish_state("sq/again", 1)
    second = [s.env["seq"] for s in t.sent[mark:]]
    assert sorted(second) == list(range(1, len(second) + 1)), second
    assert 0 not in first + second


def test_scen_bcc_seq(rig):
    run_seq(rig)
    run_seq_restart_of_one_client(rig)


def run_ts(rig):
    clock = FakeClock()
    c, t, k = rig.started(clock=clock)
    c.publish_state("ts/a", 1)
    clock.wall = 1_800_000_000 - clock.now()
    c.publish_state("ts/b", 1)
    assert "ts" not in t.named("ts/a")[0].env
    assert t.named("ts/b")[0].env["ts"] == 1_800_000_000
    assert all(s.env.get("ts", 1_800_000_000) >= 1_000_000_000 for s in t.sent)


def run_ts_never_since_boot(rig):
    """A clock that reads seconds since boot is not a known clock: no `ts` is written."""
    clock = FakeClock(wall=12_345.0)
    c, t, k = rig.started("ts-boot", clock=clock)
    c.publish_state("ts/boot", 1)
    assert t.sent and not [s for s in t.sent if "ts" in s.env]


def test_scen_bcc_ts(rig):
    run_ts(rig)
    run_ts_never_since_boot(rig)


def test_scen_bcc_retained_expiry(rig):
    c, t, k = rig.started()
    c.declare_interval("x/v", 5)
    c.declare_interval("z/v", 0.01)
    for name in ("x/v", "y/v", "z/v"):
        c.publish_state(name, 1)
    assert [t.named(n)[0].env["exp"] for n in ("x/v", "y/v", "z/v")] == [15, 86400, 1]


def test_scen_bcc_retained_expiry_interval(wire):
    c = wire.started("app-1")
    c.declare_interval("x/v", 5)
    c.publish_state("x/v", 1)
    packet = _one(wire, "x/v")[0]
    assert packet["expiry"] == 15 == _body(packet)["exp"]


class _Pairs(list):
    pass


def _keys(payload):
    return [k for k, _ in json.loads(payload, object_pairs_hook=_Pairs)]


def test_scen_bcc_envelope_keys(wire):
    c = wire.started("app-1", clock=FakeClock())
    got = []
    reader = wire.started("reader-1")
    for name in ("ek/s", "ek/e", "ek/s2", "ek/e2"):
        reader.subscribe(name, got.append)
    wait_until(lambda: any("ek/e2" in x for s in wire.proxy.packets("SUBSCRIBE") for x in s["filters"]))
    import time
    time.sleep(0.3)         # the event is not retained: let the broker take the subscriptions
    c.publish_state("ek/s", 1)
    c.publish_event("ek/e", "go", {"a": 1})
    state_packet, event_packet = _one(wire, "ek/s")[0], _one(wire, "ek/e")[0]
    common = {"ns", "type", "src", "scope", "seq"}
    assert sorted(_keys(state_packet["payload"])) == sorted(common | {"val", "exp"})
    assert sorted(_keys(event_packet["payload"])) == sorted(common | {"evt", "data"})
    peer = wire.peer()
    for name, packet in (("ek/s2", state_packet), ("ek/e2", event_packet)):
        body = dict(reversed(list(_body(packet).items())))
        body["ns"] = name
        peer.publish(name, body)
    wait_until(lambda: len(got) == 4)
    by_name = {surface.field(m, "ns"): m for m in got}
    for original, shuffled, fields in (("ek/s", "ek/s2", ("type", "val", "src", "scope", "seq")),
                                       ("ek/e", "ek/e2", ("type", "evt", "data", "src", "seq"))):
        for f in fields:
            assert surface.field(by_name[original], f) == surface.field(by_name[shuffled], f), f


# --- every interval fits every field it is written into (the door) --------------------------------
#: The largest interval whose expiry, 3 times it, fills MQTT 5's 4-byte Message Expiry Interval.
LARGEST = 1_431_655_765
WIDEST = 2 ** 32 - 1


def test_scen_bcc_retained_expiry_interval__every_interval_fits_the_field(rig):
    """An interval up to LARGEST is accepted and its expiry fits 4 bytes; one above it is
    refused at the declaration, as the configured heartbeat interval and tick are."""
    c, t, k = rig.started("door-1")
    c.declare_interval("big/max", LARGEST)
    assert surface.accepted(c.publish_state("big/max", 1))
    assert t.named("big/max")[-1].env["exp"] == WIDEST
    for over in (LARGEST + 1, LARGEST + 0.5, 2e9, 1e10, 1e300):
        with pytest.raises(ValueError):
            c.declare_interval("big/over", over)
    assert surface.accepted(c.publish_state("big/over", 1))
    assert t.named("big/over")[-1].env["exp"] == 86400      # no interval was recorded
    surface.make_client("door-2", transport=FakeTransport(k), clock=k,
                        heartbeat_interval_s=LARGEST, tick_ms=LARGEST * 1000)
    for key, over in (("heartbeat_interval_s", LARGEST + 1), ("heartbeat_interval_s", 2e9),
                      ("tick_ms", LARGEST * 1000 + 1), ("tick_ms", 1e300)):
        with pytest.raises(ValueError):
            surface.make_client("door-3", transport=FakeTransport(k), clock=k, **{key: over})


def test_scen_bcc_retained_expiry_interval__largest_on_the_wire(wire):
    c = wire.started("door-4")
    c.declare_interval("big/wire", LARGEST)
    assert surface.accepted(c.publish_state("big/wire", 1))
    packet = _one(wire, "big/wire")[0]
    assert packet["expiry"] == WIDEST == _body(packet)["exp"]


# --- a frame that cannot be written is refused, never raised (the wire guard) ---------------------
class _FourByteExpiry(FakeTransport):
    """Writes a retained message's expiry into 4 bytes, as MQTT 5 does: a wider one raises."""

    def __init__(self, clock):
        super().__init__(clock)
        self.raised = 0

    def send(self, message, qos, retain):
        exp = getattr(message, "exp", None)
        if retain and exp is not None and not 0 <= exp <= WIDEST:
            self.raised += 1
            raise struct.error(f"'L' format requires 0 <= number <= {WIDEST}")
        return super().send(message, qos, retain)


def plant_expiry_past_the_door(monkeypatch, interval):
    """A name declared `interval` gets an expiry wider than 4 bytes: what the door keeps out,
    planted past it."""
    from composeio.bus_contract import session
    real = session.expiry_for
    monkeypatch.setattr(session, "expiry_for", lambda i: WIDEST + 6 if i == interval else real(i))


def test_scen_bcc_publish_state__unwritable_frame_refused(rig, monkeypatch):
    """A publish whose frame the transport cannot write returns a refusal counted in
    `send_refused_type`, moves no `sent` and uses no `seq`; one held while the link was down is
    dropped at the flush and counted in `send_dropped_down`, and the link stays up."""
    plant_expiry_past_the_door(monkeypatch, 7777)
    k = FakeClock()
    c, t, k = rig.started("guard-1", clock=k, transport=_FourByteExpiry(k))
    c.declare_interval("gw/big", 7777)
    assert surface.accepted(c.publish_state("gw/a", 1))
    before = c.counters()
    refused = c.publish_state("gw/big", 1)
    assert not surface.accepted(refused) and t.raised == 1
    assert surface.accepted(c.publish_state("gw/b", 1))
    after = c.counters()
    assert (after["send_refused_type"] - before["send_refused_type"],
            after["sent"] - before["sent"]) == (1, 1)
    assert t.named("gw/b")[-1].env["seq"] == t.named("gw/a")[-1].env["seq"] + 1
    t.refuse_all = True
    t.set_link(False)
    connects = c.counters()["connects"]
    assert surface.accepted(c.publish_state("gw/big", 2))      # held
    assert surface.accepted(c.publish_state("gw/c", 3))        # held behind it
    t.refuse_all = False
    k.advance(10)
    assert t.raised == 2 and c.link_state() == "ok"
    assert c.counters()["connects"] - connects == 1
    assert c.counters()["send_dropped_down"] - after["send_dropped_down"] == 1
    assert [s.env["val"] for s in t.named("gw/c")] == [3]
    assert not t.named("gw/big")
    assert surface.accepted(c.publish_state("gw/d", 4)) and t.named("gw/d")


def test_scen_bcc_publish_state__unserialisable_envelope_refused(rig):
    """A message forwarded to an exported name whose value cannot be written as JSON returns a
    refusal counted in `send_refused_type`; nothing is raised and nothing is sent."""
    c, t, k = rig.started("guard-3", export=["fx/x"])
    message = surface.core().Delivered("fx/x", "state", val={"a": {1, 2}}, src="n1")
    before = c.counters()
    result = surface.forward(c, message)
    assert not surface.accepted(result)
    after = c.counters()
    assert (after["send_refused_type"] - before["send_refused_type"],
            after["sent"] - before["sent"]) == (1, 0)
    assert not t.named("fx/x")
