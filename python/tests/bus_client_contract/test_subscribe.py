"""Spec 109: subscribe and delivery."""
from __future__ import annotations

import json

import pytest

from . import surface
from ._rig import event, state, wait_until

NOT_BUILT = "spec 109 core not built"


def _collect(into):
    return lambda m: into.append(m)


def _vals(messages):
    return [surface.field(m, "val") for m in messages]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_subscribe_exact(wire):
    c = wire.started("app-1")
    before = c.counters()["subscribe_refused"]
    assert surface.accepted(c.subscribe("office_lights", lambda m: None))
    long_name = "n/" + "y" * 94
    assert not surface.accepted(c.subscribe(long_name, lambda m: None))
    assert not surface.accepted(c.subscribe("a/+", lambda m: None))
    assert c.counters()["subscribe_refused"] - before == 2

    def filters():
        return [f for s in wire.proxy.packets("SUBSCRIBE") for f in s["filters"]]

    wait_until(lambda: "composeio/+/office_lights" in filters())
    c.subscribe("zz/marker", lambda m: None)
    wait_until(lambda: "composeio/+/zz/marker" in filters())
    assert filters().count("composeio/+/office_lights") == 1
    assert not [f for f in filters() if "n/yyy" in f or "/a/" in f]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_subscribe_pattern(wire):
    c = wire.started("app-1")
    got = []
    assert surface.accepted(c.subscribe_pattern("p/*", _collect(got)))
    wait_until(lambda: wire.proxy.packets("SUBSCRIBE"))
    peer = wire.peer()
    import time
    time.sleep(0.3)
    for name in ("q/a", "p/a", "p/b/c"):
        peer.publish(name, state(name, 1))
    wait_until(lambda: len(got) >= 2)
    time.sleep(0.3)
    assert sorted(surface.field(m, "ns") for m in got) == ["p/a", "p/b/c"]

    narrow = wire.started("narrow-1", pattern_subscriptions=False)
    before = narrow.counters()["subscribe_refused"]
    refused = []
    assert not surface.accepted(narrow.subscribe_pattern("p/*", _collect(refused)))
    assert narrow.counters()["subscribe_refused"] - before == 1
    assert narrow.health()["pattern_subscriptions"] is False
    assert c.health()["pattern_subscriptions"] is True
    assert not [f for s in wire.proxy.connections[-1].of("SUBSCRIBE") for f in s["filters"]
                if "/p/" in f]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_subscription_capacity(rig):
    c, t, k = rig.started(subscription_capacity=24)
    subs = [c.subscribe(f"cap/{i}", lambda m: None) for i in range(24)]
    assert all(surface.accepted(s) for s in subs)
    before = c.counters()["subscribe_refused"]
    assert not surface.accepted(c.subscribe("cap/24", lambda m: None))
    assert c.counters()["subscribe_refused"] - before == 1
    assert c.health()["subscription_capacity"] == 24
    c.unsubscribe(subs[0])
    got = []
    assert surface.accepted(c.subscribe("cap/24", _collect(got)))
    t.deliver(state("cap/24", 7))
    assert _vals(got) == [7]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_own_echo(wire):
    c = wire.started("app-1")
    got = []
    c.subscribe("echo/v", _collect(got))
    wait_until(lambda: wire.proxy.packets("SUBSCRIBE"))
    import time
    time.sleep(0.3)
    drops = {k: v for k, v in c.counters().items() if "drop" in k}
    c.publish_state("echo/v", "mine")
    peer = wire.peer()
    peer.publish("echo/v", state("echo/v", "echoed", src="app-1"))     # an echo, from the broker
    peer.publish("echo/v", state("echo/v", "theirs", src="other"))
    wait_until(lambda: "theirs" in _vals(got))
    time.sleep(0.3)
    assert _vals(got) == ["theirs"]
    assert {k: v for k, v in c.counters().items() if "drop" in k} == drops


def run_receive_types(rig):
    c, t, k = rig.started()
    got = []
    for name in ("rt/e", "rt/s", "_device/n1/heartbeat", "rt/z", "rt/12"):
        c.subscribe(name, _collect(got))
    before = c.counters()["recv_dropped_unknown_type"]
    t.deliver(event("rt/e", "go", {}))
    t.deliver(state("rt/s", 1))
    t.deliver({"ns": "_device/n1/heartbeat", "type": "heartbeat", "src": "n1", "seq": 1,
               "val": {"node": "n1", "interval_s": 5, "uptime_s": 1}})
    t.deliver({"ns": "rt/z", "type": "zzz", "val": 1, "src": "p", "seq": 2})
    t.deliver({"ns": "rt/12", "type": 12, "val": 1, "src": "p", "seq": 3})
    assert [(surface.field(m, "ns"), surface.field(m, "type")) for m in got] == [
        ("rt/e", "event"), ("rt/s", "state"), ("_device/n1/heartbeat", "heartbeat")]
    assert c.counters()["recv_dropped_unknown_type"] - before == 2


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_receive_types(rig):
    run_receive_types(rig)


def run_delivery_state(rig):
    c, t, k = rig.started(manual_delivery=True)
    got = []
    for name in ("ds/v", "ds/a", "ds/b"):
        c.subscribe(name, _collect(got))
    before = c.counters()["coalesced"]
    for value in (1, 2, 3):
        t.deliver(state("ds/v", value))
    surface.drain(c)
    seen = _vals(got)
    assert seen and seen[-1] == 3 and seen == sorted(seen)
    assert c.counters()["coalesced"] - before == 3 - len(seen)
    got.clear()
    t.deliver(state("ds/a", "a"))
    t.deliver(state("ds/b", "b"))
    surface.drain(c)
    assert sorted(_vals(got)) == ["a", "b"]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_delivery_state(rig):
    run_delivery_state(rig)


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_delivery_event(rig):
    for index, size in enumerate((16, 4)):
        c, t, k = rig.started(f"app-{index}", manual_delivery=True, event_buffer=size)
        got = []
        c.subscribe("de/j", _collect(got))
        before = c.counters()["events_dropped"]
        for n in range(1, 11):
            t.deliver(event("de/j", "jump", {"n": n}))
        surface.drain(c)
        seen = [surface.field(m, "data")["n"] for m in got]
        dropped = c.counters()["events_dropped"] - before
        if size == 16:
            assert seen == list(range(1, 11)) and dropped == 0
        else:
            assert seen == sorted(set(seen)) and seen and seen[-1] == 10
            assert dropped == 10 - len(seen) and dropped > 0


def run_envelope_read(rig):
    c, t, k = rig.started()
    got = []
    c.subscribe("x", _collect(got))
    before = c.counters()["recv_dropped_no_val"]
    t.deliver(ns="x", raw=b'{"ns":"x","val":{"type":"event","src":"nested"}}')
    assert len(got) == 1
    assert (surface.field(got[0], "type"), surface.field(got[0], "src")) == ("state", "")
    assert surface.field(got[0], "val") == {"type": "event", "src": "nested"}
    t.deliver(ns="x", raw=b'{"ns":"x","val":1,"val":2}')
    assert surface.field(got[-1], "val") == 2
    t.deliver(ns="x", raw=b'{"ns":"x"}')
    assert len(got) == 2
    assert c.counters()["recv_dropped_no_val"] - before == 1
    t.deliver(ns="x", raw=b'{"ns":"x","val":null}')
    assert len(got) == 3 and surface.field(got[-1], "val") is None


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_envelope_read(rig):
    run_envelope_read(rig)


def _late_subscriber(wire):
    """One state retained with exp 100 and 60 s left (40 s old); one from a 3.1.1 publisher."""
    wire.peer().publish("ret/new", state("ret/new", 1, exp=100), retain=True, expiry=60)
    wire.peer(v5=False).publish("ret/old", state("ret/old", 2), retain=True)
    got = {}
    for index, name in enumerate(("ret/new", "ret/old")):
        c = wire.started(f"late-{index}")
        c.subscribe(name, lambda m, n=name: got.setdefault(n, m))
        wait_until(lambda: name in got, what=f"the retained {name}")
    return got


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_retained_on_receive(wire):
    got = _late_subscriber(wire)
    assert [surface.field(got[n], "retained") for n in ("ret/new", "ret/old")] == [True, True]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_retained_age_on_receive(wire):
    got = _late_subscriber(wire)
    assert surface.field(got["ret/new"], "age_s") == pytest.approx(40, abs=1)
    # CHOICE: an unknown age is None.
    assert surface.field(got["ret/old"], "age_s") is None


def _payload_of(size):
    body = {"ns": "rs/v", "type": "state", "src": "p", "seq": 1, "val": ""}
    body["val"] = "x" * (size - len(json.dumps(body)))
    return json.dumps(body).encode()


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_receive_size(rig):
    c, t, k = rig.started(receive_limit_bytes=512)
    got = []
    c.subscribe("rs/v", _collect(got))
    before = c.counters()["recv_dropped_size"]
    assert [len(_payload_of(n)) for n in (512, 513)] == [512, 513]
    t.deliver(ns="rs/v", raw=_payload_of(512))
    assert len(got) == 1
    t.deliver(ns="rs/v", raw=_payload_of(513))
    assert len(got) == 1
    assert c.counters()["recv_dropped_size"] - before == 1
