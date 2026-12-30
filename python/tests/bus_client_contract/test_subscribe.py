"""Spec 109: subscribe and delivery."""
from __future__ import annotations

import json

import pytest

from . import surface
from ._rig import event, state, wait_until


def _collect(into):
    return lambda m: into.append(m)


def _vals(messages):
    return [surface.field(m, "val") for m in messages]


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


def run_pattern_matched_by_the_client(rig):
    """The client matches a pattern itself: what the transport hands it outside the pattern
    reaches no pattern subscriber, whatever filter the broker held."""
    c, t, k = rig.started("pat-1")
    got = []
    assert surface.accepted(c.subscribe_pattern("p/*", _collect(got)))
    for name in ("q/a", "p/a", "pq/a", "p/b/c"):
        t.deliver(state(name, 1))
    assert sorted(surface.field(m, "ns") for m in got) == ["p/a", "p/b/c"]


def test_scen_bcc_subscribe_pattern(wire, rig):
    run_pattern_matched_by_the_client(rig)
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


def run_never_older_after_newer(rig):
    """A handler that publishes the name it was handed puts the new value after every delivery
    already waiting: no subscriber is handed a value older than one it was handed."""
    c, t, k = rig.client("ds-2")
    one, two = [], []

    def first(message):
        one.append(surface.field(message, "val"))
        if surface.field(message, "val") == 1:
            surface.internal_publish(c, "ds/x", 2)

    surface.internal_subscribe(c, "ds/x", first)
    surface.internal_subscribe(c, "ds/x", lambda m: two.append(surface.field(m, "val")))
    surface.internal_publish(c, "ds/x", 1)
    assert one == [1, 2] and two == [1, 2], (one, two)


def test_scen_bcc_delivery_state(rig):
    run_delivery_state(rig)
    run_never_older_after_newer(rig)


def run_one_delivery_per_message(rig):
    """A message the transport hands over twice (the broker sends one copy per matching filter)
    is delivered once to each subscription and counted once; the client holds no two broker
    filters that overlap."""
    c, t, k = rig.started("once-1")
    exact, pattern = [], []
    c.subscribe("p/a", _collect(exact))
    c.subscribe_pattern("p/*", _collect(pattern))
    assert "composeio/+/p/#" in t.filters and "composeio/+/p/a" not in t.filters, t.filters
    before = c.counters()["received"]
    copy = event("p/a", "go", {"n": 1})
    t.deliver(copy)
    t.deliver(copy)
    t.deliver(copy, retained=True)
    assert (len(exact), len(pattern)) == (1, 1)
    assert c.counters()["received"] - before == 1
    t.deliver(event("p/a", "go", {"n": 2}))
    assert (len(exact), len(pattern)) == (2, 2)


def wire_one_delivery_per_message(wire):
    import collections
    import time
    c = wire.started("once-2")
    calls = []
    c.subscribe("po/a", lambda m: calls.append("exact"))
    c.subscribe_pattern("po/*", lambda m: calls.append("pattern"))
    c.subscribe("po/b", lambda m: calls.append("exact-b"))
    time.sleep(0.5)
    before = c.counters()["received"]
    wire.peer().publish("po/a", event("po/a", "go", {}, src="other"))
    wait_until(lambda: len(calls) >= 2, what="the event")
    time.sleep(0.5)
    assert collections.Counter(calls) == {"exact": 1, "pattern": 1}, calls
    assert c.counters()["received"] - before == 1


def test_scen_bcc_delivery_event(rig, request):
    run_one_delivery_per_message(rig)
    wire_one_delivery_per_message(request.getfixturevalue("wire"))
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
            assert seen == [7, 8, 9, 10], "an overflow sheds the OLDEST (REQ-BCC-DELIVERY-EVENT)"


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


#: Received texts the client refuses (IF-BCC-ENVELOPE-READER, the last row): each is dropped whole
#: and counted once in `recv_dropped_malformed`, and nothing raises.
MALFORMED = (
    b'{"ns":"\\ud800","val":1}',                                     # a bad escape in the name
    b'{"ns":"mx/v","type":"event","evt":"\\ud800","data":{}}',       # ... in the tag
    b'{"ns":"mx/v","val":"\\udfff"}',                                # ... in the value
    b'{"ns":"mx/v","val":' + b"[" * 30000 + b"]" * 30000 + b"}",      # past what a parser holds
    b'{"ns":"mx/v","val":NaN}', b'{"ns":"mx/v","val":Infinity}',      # not JSON
    b'{"ns":"mx/v","val":1e999}',                                     # not finite
    b'{"ns":"_device/z/heartbeat","type":"heartbeat","src":"z","seq":1,'
    b'"val":{"node":["z"],"interval_s":5}}',                          # a node that is no id
    b'{"ns":"_device/z/heartbeat","type":"heartbeat","src":"z","seq":2,'
    b'"val":{"node":"z","interval_s":5,"online":"yes"}}',             # online not a boolean
)


def run_malformed_dropped(rig):
    c, t, k = rig.started("mx-1")
    got = []
    for name in ("mx/v", "_device/z/heartbeat"):
        c.subscribe(name, _collect(got))
    for payload in MALFORMED:
        before = c.counters()["recv_dropped_malformed"]
        t.deliver(ns="mx/v", raw=payload)
        assert c.counters()["recv_dropped_malformed"] - before == 1, payload[:60]
    assert got == []
    t.deliver(state("mx/v", "good"))
    assert _vals(got) == ["good"]


def wire_malformed_never_takes_the_link(wire):
    """Retained on a real broker, a message of each kind stays harmless: the client stays
    connected, counts it, and goes on delivering (it never reconnects in a loop)."""
    import time
    peer = wire.peer()
    poisons = {"mw/surrogate": MALFORMED[0], "mw/deep": MALFORMED[3],
               "mw/src": json.dumps(state("mw/src", 1, src="bad#")).encode()}
    for name, payload in poisons.items():
        peer.publish(name, payload, retain=True)
    c = wire.started("mx-2")
    got = []
    for name in list(poisons) + ["mw/good"]:
        c.subscribe(name, _collect(got))
    c.declare_interval("mw/src", 5)
    time.sleep(2)
    peer.publish("mw/good", state("mw/good", "after"))
    wait_until(lambda: "after" in _vals(got), what="a message after the bad ones")
    assert c.link_state() == "ok" and c.counters()["connects"] == 1
    assert c.counters()["recv_dropped_malformed"] == 2
    assert [surface.field(m, "src") for m in got if surface.field(m, "ns") == "mw/src"] == ["bad#"]
    for name in poisons:
        peer.publish(name, b"", retain=True)


def test_scen_bcc_envelope_read(rig, request):
    run_envelope_read(rig)
    run_malformed_dropped(rig)
    wire_malformed_never_takes_the_link(request.getfixturevalue("wire"))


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


def run_late_subscriber_in_one_client(rig):
    """A second subscription to a name the client already holds, made after the value arrived,
    is handed the current value first, marked retained, with its age; so is a late subscriber
    of the internal bus."""
    c, t, k = rig.started("late-in")
    first, second = [], []
    c.subscribe("lt/x", _collect(first))
    t.deliver(state("lt/x", 7), retained=True, age_s=5)
    k.advance(10)
    c.subscribe("lt/x", _collect(second))
    assert _vals(second) == [7] and surface.field(second[0], "retained") is True
    assert surface.field(second[0], "age_s") == pytest.approx(15)
    t.deliver(state("lt/x", 8))
    assert _vals(first) == [7, 8] and _vals(second) == [7, 8]
    surface.internal_publish(c, "lt/i", 3)
    inner = []
    surface.internal_subscribe(c, "lt/i", _collect(inner))
    assert _vals(inner) == [3] and surface.field(inner[0], "retained") is True


def wire_late_subscriber_in_one_client(wire):
    wire.peer().publish("ret/one", state("ret/one", 9, exp=100), retain=True, expiry=100)
    c = wire.started("late-one")
    first, second = [], []
    c.subscribe("ret/one", _collect(first))
    wait_until(lambda: first, what="the retained value")
    c.subscribe("ret/one", _collect(second))
    wait_until(lambda: second, what="the current value for the second subscription")
    assert _vals(second) == [9] and surface.field(second[0], "retained") is True


def test_scen_bcc_retained_on_receive(wire, rig):
    got = _late_subscriber(wire)
    assert [surface.field(got[n], "retained") for n in ("ret/new", "ret/old")] == [True, True]
    run_late_subscriber_in_one_client(rig)
    wire_late_subscriber_in_one_client(wire)


def test_scen_bcc_retained_age_on_receive(wire):
    got = _late_subscriber(wire)
    assert surface.field(got["ret/new"], "age_s") == pytest.approx(40, abs=1)
    # CHOICE: an unknown age is None.
    assert surface.field(got["ret/old"], "age_s") is None


def _payload_of(size):
    body = {"ns": "rs/v", "type": "state", "src": "p", "seq": 1, "val": ""}
    body["val"] = "x" * (size - len(json.dumps(body)))
    return json.dumps(body).encode()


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


# --- one delivery per message, and what a copy is ------------------------------------------------
def _boot_event():
    """A boot event with no `ts`: a new run's copy of it is byte-identical to the last run's."""
    return {"ns": "rs/e", "type": "event", "evt": "boot", "data": {}, "src": "n1",
            "scope": "global", "seq": 5}


def _beat_of(node, seq, uptime=None, online=None):
    body = {"node": node, "interval_s": 5}
    if uptime is not None:
        body["uptime_s"] = uptime
    if online is not None:
        body["online"] = online
    return {"ns": f"_device/{node}/heartbeat", "type": "heartbeat", "val": body, "src": node,
            "scope": "global", "seq": seq}


def test_scen_bcc_delivery_event__restarted_node_first_message_delivered(rig):
    """A restarted node's first message is never dropped as a copy of its last run's: what makes
    the receiver forget a node's last counted seq (its will, a beat saying `online` false, a fall
    of its uptime) also forgets the copies it remembers of that node. A live node's periodic
    online health forgets neither (the control); a copy with no restart is still dropped."""
    c, t, k = rig.started("rx-rerun")
    got, beats = [], []
    c.subscribe("rs/e", _collect(got))
    c.subscribe("_device/n1/heartbeat", _collect(beats))
    t.deliver(_beat_of("n1", 3, uptime=100))
    received = c.counters()["received"]
    t.deliver(_boot_event())
    t.deliver(_boot_event())                            # a copy: no restart in between
    assert len(got) == 1
    t.deliver({"ns": "_device/n1/health", "type": "state", "val": {"online": True}, "src": "n1",
               "scope": "global", "seq": 4})            # a live node's periodic health
    t.deliver(_boot_event())
    assert len(got) == 1, "an online health of a live node is not a restart"
    for n, trigger in enumerate((_beat_of("n1", 1, uptime=0.5),                 # uptime fell
                                 {"ns": "_device/n1/health", "type": "state",   # its will
                                  "val": {"online": False}, "src": "n1", "scope": "global",
                                  "seq": 0},
                                 _beat_of("n1", 2, online=False)), start=2):    # offline beat
        t.deliver(trigger)
        t.deliver(trigger)                              # the trigger's own copy is still a copy
        t.deliver(_boot_event())
        assert len(got) == n, f"the first message after restart trigger {n - 1} was dropped"
    assert len(beats) == 3, [surface.field(b, "seq") for b in beats]
    # The event, the health, then three triggers and three events.
    assert c.counters()["received"] - received == 1 + 1 + 3 + 3


def run_retained_copy_without_seq(rig):
    """A publisher that writes no `seq`: the broker's retained copy on a new filter, identical in
    bytes and src to the message last read on that name, is not delivered again. A live message
    with no `seq` is never a copy: two equal events are two events, two equal states two states."""
    c, t, k = rig.started("once-noseq")
    exact, pattern = [], []
    c.subscribe("nq/a", _collect(exact))
    value = {"ns": "nq/a", "type": "state", "val": 1, "src": "legacy", "scope": "global"}
    before = c.counters()["received"]
    t.deliver(value)
    c.subscribe_pattern("nq/*", _collect(pattern))      # handed the stored copy
    t.deliver(value, retained=True)                     # the broker's copy on the new filter
    assert (_vals(exact), _vals(pattern)) == ([1], [1])
    assert c.counters()["received"] - before == 1
    t.deliver(value)                                    # live, again: a second state
    assert (_vals(exact), _vals(pattern)) == ([1, 1], [1, 1])
    t.deliver({**value, "val": 2}, retained=True)       # retained, but not the last read
    assert (_vals(exact), _vals(pattern)) == ([1, 1, 2], [1, 1, 2])
    events = []
    c.subscribe("nq/e", _collect(events))
    tick = {"ns": "nq/e", "type": "event", "evt": "tick", "data": {}, "src": "legacy",
            "scope": "global"}
    t.deliver(tick)
    t.deliver(tick)
    assert len(events) == 2


def wire_retained_copy_without_seq(wire):
    import time
    wire.peer().publish("nw/a", {"ns": "nw/a", "type": "state", "val": 1, "src": "legacy",
                                 "scope": "global"}, retain=True)
    c = wire.started("once-noseq-2")
    exact, pattern = [], []
    c.subscribe("nw/a", _collect(exact))
    wait_until(lambda: exact, what="the retained value")
    before = c.counters()["received"]
    c.subscribe_pattern("nw/*", _collect(pattern))
    wait_until(lambda: any("nw/#" in f for s in wire.proxy.packets("SUBSCRIBE")
                           for f in s["filters"]), what="the pattern's SUBSCRIBE")
    time.sleep(1.0)                                     # the broker's retained copy arrives
    assert (len(exact), len(pattern)) == (1, 1), (_vals(exact), _vals(pattern))
    assert c.counters()["received"] - before == 0


def test_scen_bcc_delivery_state__retained_copy_without_seq(rig, request):
    run_retained_copy_without_seq(rig)
    wire_retained_copy_without_seq(request.getfixturevalue("wire"))


# --- a cleared retained value --------------------------------------------------------------------
def run_cleared_value_not_handed(rig):
    """A cleared retained value (an empty payload on its name) removes the value a later
    subscriber in the same client would be handed, on the bus and, for an imported name, on the
    internal bus. Before the clear a later subscriber is handed it (the control); a value after
    the clear is handed again."""
    c, t, k = rig.started("clear-1", **{"import": ["cl/i"]})
    first = []
    c.subscribe("cl/x", _collect(first))
    c.subscribe("cl/i", lambda m: None)
    t.deliver(state("cl/x", "old"), retained=True)
    t.deliver(state("cl/i", "old-i"), retained=True)
    control = []
    c.subscribe("cl/x", _collect(control))
    assert _vals(control) == ["old"], "no stored value to clear: the check observed nothing"
    inner_control = []
    surface.internal_subscribe(c, "cl/i", _collect(inner_control))
    assert _vals(inner_control) == ["old-i"]
    t.deliver(ns="cl/x", raw=b"")
    t.deliver(ns="cl/i", raw=b"")
    late, inner_late = [], []
    c.subscribe("cl/x", _collect(late))
    surface.internal_subscribe(c, "cl/i", _collect(inner_late))
    assert late == [] and inner_late == [], (_vals(late), _vals(inner_late))
    t.deliver(state("cl/x", "new"))
    later = []
    c.subscribe("cl/x", _collect(later))
    assert _vals(later) == ["new"]


def wire_cleared_value_not_handed(wire):
    import time
    peer = wire.peer()
    peer.publish("cw/x", state("cw/x", "old", src="other"), retain=True)
    c = wire.started("clear-2")
    first = []
    c.subscribe("cw/x", _collect(first))
    wait_until(lambda: first, what="the retained value")
    dropped = c.counters()["recv_dropped_malformed"]
    peer.publish("cw/x", b"", retain=True)              # the broker deletes its retained value
    wait_until(lambda: c.counters()["recv_dropped_malformed"] > dropped, what="the clear")
    late = []
    c.subscribe("cw/x", _collect(late))
    fresh = wire.started("clear-3")
    other = []
    fresh.subscribe("cw/x", _collect(other))
    time.sleep(1.0)
    assert late == [] and other == [], (_vals(late), _vals(other))


def test_scen_bcc_retained_on_receive__cleared_value_not_handed(rig, request):
    run_cleared_value_not_handed(rig)
    wire_cleared_value_not_handed(request.getfixturevalue("wire"))


# --- a restarted publisher's held boot event, and every copy withheld is counted
class _Pump:
    """Carries what publisher transports sent to a receiver's transport, in the order sent."""

    def __init__(self, into):
        self.into, self.done = into, {}

    def __call__(self, source):
        for s in source.sent[self.done.get(id(source), 0):]:
            self.into.deliver(s.env, retained=s.retain)
        self.done[id(source)] = len(source.sent)


def test_scen_bcc_delivery_event__restarted_publisher_held_boot_event_delivered(rig):
    """A publisher with no clock (no `ts`) publishes a boot event before its start, so it is held.
    It runs 20 s, then dies, and the receiver never hears its will. Its new run holds the same boot
    event: the same src, seq and bytes as the last run's. The new run's first beat reaches the
    receiver before the held event (its uptime fell: a restart), so the event is delivered."""
    c, t, k = rig.started("rx-reboot")
    c.declare_node("rb/state", "n7")
    got = []
    c.subscribe("rb/boot", _collect(got))
    pump = _Pump(t)
    for run in (1, 2):
        p, tp, kp = rig.client("n7")
        p.publish_event("rb/boot", "boot", {})
        p.start()
        kp.advance(0)
        pump(tp)
        boots = [s for s in tp.sent if s.env["ns"] == "rb/boot"]
        assert len(boots) == 1 and "ts" not in boots[0].env, "the boot event must carry no ts"
        if run == 1:
            first = json.dumps(boots[0].env, sort_keys=True)
            for _ in range(4):
                kp.advance(5)
                k.advance(5)
                pump(tp)
            k.advance(10)                               # it died; its will never reached us
        else:
            assert json.dumps(boots[0].env, sort_keys=True) == first, "not the same bytes"
    assert len(got) == 2, "the new run's held boot event was dropped as a copy of the last run's"


def test_scen_bcc_delivery_state__withheld_copy_counted(rig):
    """Every copy the client withholds moves `recv_duplicate` by one and moves `received` not at
    all: a live message read again (same src, seq and bytes), the broker's retained copy on a new
    filter, and a seq-less publisher's retained copy. What is delivered never moves it: a new
    value, and a seq-less live message equal to the last (two equal events are two events)."""
    c, t, _ = rig.started("dup-count")
    got = []
    c.subscribe("dc/a", _collect(got))

    def moved(message, **where):
        before = c.counters()
        t.deliver(message, **where)
        after = c.counters()
        return after["recv_duplicate"] - before["recv_duplicate"], after["received"] - before["received"]

    value = state("dc/a", 1, src="p1")
    assert moved(value) == (0, 1)
    assert moved(value) == (1, 0), "a live copy"
    c.subscribe_pattern("dc/*", _collect([]))
    assert moved(value, retained=True) == (1, 0), "the retained copy on the new filter"
    assert moved(state("dc/a", 2, src="p1")) == (0, 1)
    legacy = {"ns": "dc/a", "type": "state", "val": 3, "src": "old", "scope": "global"}
    assert moved(legacy) == (0, 1)
    assert moved(legacy, retained=True) == (1, 0), "a seq-less retained copy"
    assert moved(legacy) == (0, 1), "a live seq-less message is never a copy"
    assert _vals(got) == [1, 2, 3, 3]
