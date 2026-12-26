"""A later consumer of a name the MQTT transport already subscribed gets what it gets on main (abb0255).

[SPEC:CXC-INTENT-DELIVERY]. The transport subscribes each broker filter once per connection, so the broker
sends a later consumer of a live filter no retained copy, and the bus hands it nothing either: it gets the
deliveries from its subscription on. `subscribe`, `subscribe_receipts` and `subscribe_pattern` return False.
A consumer that wants the current value reads `get_state`.

The values pinned below are what main gives the LATER consumer, measured against abb0255 on mosquitto 2.1.2
by a probe that ran these orders on main's tree and recorded each consumer's calls: a later on-change consumer
and a later consumer of a held pattern get nothing until the next publish, then that publish once with the
old value 7; a consumer whose filter is NEW (a pattern after an exact name) gets the broker's retained copy
as `(7, 7)`, then the next publish. Receipts did not exist on main; a later receipts consumer gets what a
later on-change consumer gets. Where main differs it is by a copy that this branch removes: main sends a
SUBSCRIBE for each later exact consumer, so its existing pattern subscribers and `on_message` monitors get
the retained value again, and over overlapping filters main delivers a publish once per filter (this branch
once, with the `old` main's first copy carried: the value that subscriber last saw). A later direct
`Transport.subscribe` callback on a name the transport already subscribes gets nothing at the join; main
gave it the retained value, because main sent a SUBSCRIBE for every call.

Every row: `fam/<row> = 7` is retained on a REAL mosquitto on 127.0.0.1 by a bus that has stopped; a first
consumer subscribes and receives it; a second, independent consumer subscribes; then a publisher sends 8.
"""
from __future__ import annotations

import time

import pytest

from composebus.namespace import Scope

from .test_mqtt_overlap_delivers_once import _bus, _wait, broker  # noqa: F401  (a fixture)

VALUE, NEXT = 7, 8
#: How long a test waits for a copy that must NOT come; a slow run can miss a late one (pass a regression),
#: never fail a correct build.
QUIET_S = 0.8


def _retained(port, name):
    from .test_mqtt_overlap_delivers_once import _retain
    _retain(port, ((name, VALUE),))


def _receipts(bus, name, got):
    return bus.subscribe_receipts(name, lambda m: got.append(m.value))


def _changes(bus, name, got):
    return bus.subscribe(name, lambda ns, new, old=None: got.append((new, old)))


def _family(bus, name, got):
    return bus.subscribe_pattern("fam/*", lambda ns, new, old=None: got.append((new, old)) if ns == name else None)


def _counting(transport, sent):
    """Record every composeio/ SUBSCRIBE the transport sends."""
    inner = transport._sub

    def sub(client, topic, options, properties=None):
        sent.append(topic)
        return inner(client, topic, options, properties)
    transport._sub = sub


def _publish_next(port, name):
    pub, _ = _bus(port, f"next-{port}")
    try:
        pub.register_namespace(name, "json", scope=Scope.GLOBAL)
        pub.publish_state(name, NEXT, source="agent")
        time.sleep(0.4)
    finally:
        pub.stop()


#: row -> (first consumer, second consumer, what the second gets at the join, what it gets in all)
ROWS = {
    "receipts-then-receipts": (_receipts, _receipts, [], [NEXT]),
    "changes-then-receipts": (_changes, _receipts, [], [NEXT]),
    "changes-then-changes": (_changes, _changes, [], [(NEXT, VALUE)]),
    "receipts-then-changes": (_receipts, _changes, [], [(NEXT, VALUE)]),
    "pattern-then-pattern": (_family, _family, [], [(NEXT, VALUE)]),
    # a NEW filter: the broker's retained copy for it, as on main; then the next publish ONCE (main: twice,
    # once per filter), with the old value main's first copy carried
    "exact-then-pattern": (_changes, _family, [(VALUE, VALUE)], [(VALUE, VALUE), (NEXT, VALUE)]),
}


@pytest.mark.parametrize("row", sorted(ROWS))
def test_a_second_consumer_gets_what_it_gets_on_main(broker, row):
    name = f"fam/{row.replace('-', '')}"
    _retained(broker.port, name)
    sub, t = _bus(broker.port, f"later-{row}")
    sent: list = []
    _counting(t, sent)
    first_of, second_of, at_join, in_all = ROWS[row]
    first, second = [], []
    try:
        assert first_of(sub, name, first) is False
        assert _wait(lambda: len(first) == 1, 5), f"premise: the first consumer got {first}"
        assert second_of(sub, name, second) is False
        if at_join:
            _wait(lambda: len(second) >= len(at_join), 5)
        time.sleep(QUIET_S)
        assert second == at_join, f"{row}: at the join the second consumer got {second}, main gives {at_join}"
        assert len(first) == 1, f"{row}: the first consumer was handed the value again: {first}"
        _publish_next(broker.port, name)
        _wait(lambda: len(second) > len(at_join), 5)
        time.sleep(0.3)
        assert second == in_all, f"{row}: the second consumer got {second}, main gives {in_all}"
        assert len(sent) == len(set(sent)), f"a filter was subscribed again: {sent}"
    finally:
        sub.stop()


def test_a_receipts_consumer_that_returns_after_unsubscribing_gets_the_next_publish_only(broker):
    """A plug-in reload: its receipts callback is removed (the name stays subscribed) and a new one
    is subscribed."""
    name = "fam/reload"
    _retained(broker.port, name)
    sub, _ = _bus(broker.port, "later-reload")
    first, second = [], []
    try:
        def leaving(m):
            first.append(m.value)
        sub.subscribe_receipts(name, leaving)
        assert _wait(lambda: first == [VALUE], 5), first
        sub.unsubscribe_receipts(name, leaving)
        assert _receipts(sub, name, second) is False
        time.sleep(QUIET_S)
        assert second == [], second
        _publish_next(broker.port, name)
        assert _wait(lambda: second, 5)
        time.sleep(0.3)
        assert (first, second) == ([VALUE], [NEXT]), (first, second)
    finally:
        sub.stop()


def test_a_consumer_of_a_name_the_transport_subscribed_first_gets_nothing_and_get_state_holds_it(broker):
    """The shape of ComposeApp's late transport (app.py: a transport added to a started app is
    subscribed to every namespace with a no-op callback), then a receipts consumer. On main the
    on-change consumer got nothing and `get_state` was 7."""
    name = "fam/preapp"
    _retained(broker.port, name)
    sub, t = _bus(broker.port, "later-pre")
    got: list = []
    try:
        t.subscribe(name, lambda m: None)
        assert _wait(lambda: sub.get_state(name) == VALUE, 5), "premise: the bus never got the value"
        assert _receipts(sub, name, got) is False
        time.sleep(QUIET_S)
        assert got == [], got
        assert sub.get_state(name) == VALUE
        _publish_next(broker.port, name)
        assert _wait(lambda: got, 5)
        time.sleep(0.3)
        assert got == [NEXT], got
    finally:
        sub.stop()


def test_a_command_is_never_handed_to_a_later_consumer(broker):
    """A command (an instruction, sent live, never retained) acted on by a first consumer: a second
    consumer of the name gets nothing, and the first nothing more."""
    sub, _ = _bus(broker.port, "later-cmd")
    pub, _ = _bus(broker.port, "later-cmd-pub")
    first, second = [], []
    try:
        sub.declare_command("cmd/go")
        _receipts(sub, "cmd/go", first)
        pub.declare_command("cmd/go", scope=Scope.GLOBAL)
        time.sleep(0.4)
        pub.publish_state("cmd/go", 3, source="agent")
        assert _wait(lambda: first == [3], 5), f"premise: the first consumer got {first}"
        _receipts(sub, "cmd/go", second)
        _changes(sub, "cmd/go", second)
        time.sleep(QUIET_S)
        assert (first, second) == ([3], []), (first, second)
    finally:
        pub.stop()
        sub.stop()


def test_a_later_direct_transport_subscribe_of_a_subscribed_name_gets_nothing_at_the_join(broker):
    """A NAMED DIFFERENCE from main. A callback given straight to `MQTTTransport.subscribe` for a name the
    transport already subscribes is sent no retained copy: the filter is subscribed once per connection.
    Main sent a SUBSCRIBE for every call, so it got 7 (and the bus's monitor got 7 again). It gets the next
    publish once. No caller in this tree passes a real callback there; the bus passes a no-op."""
    name = "fam/direct"
    _retained(broker.port, name)
    sub, t = _bus(broker.port, "later-direct")
    sent: list = []
    first, direct, monitor = [], [], []
    sub.on_message(lambda m: monitor.append(m.value) if m.namespace == name else None)
    try:
        _changes(sub, name, first)
        assert _wait(lambda: len(first) == 1, 5), f"premise: the bus consumer got {first}"
        _counting(t, sent)
        t.subscribe(name, lambda m: direct.append(m.value))
        time.sleep(QUIET_S)
        assert direct == [], f"the direct callback was handed {direct} at the join (main: [7])"
        _publish_next(broker.port, name)
        assert _wait(lambda: direct, 5)
        time.sleep(0.3)
        assert (direct, monitor, sent) == ([NEXT], [VALUE, NEXT], []), (direct, monitor, sent)
    finally:
        sub.stop()


def test_a_second_direct_transport_subscribe_gets_nothing_where_the_first_got_the_retained_value(broker):
    """The same difference with no bus subscription of the name: the first direct callback is sent the
    retained 7 (a first SUBSCRIBE); a second one on the same name is not (main: [7] for each)."""
    name = "fam/directtwo"
    _retained(broker.port, name)
    sub, t = _bus(broker.port, "later-direct-two")
    first, second = [], []
    try:
        t.subscribe(name, lambda m: first.append(m.value))
        assert _wait(lambda: first, 5), "premise: the first direct callback got nothing"
        t.subscribe(name, lambda m: second.append(m.value))
        time.sleep(QUIET_S)
        assert (first, second) == ([VALUE], []), (first, second)
    finally:
        sub.stop()
