"""A copy says which subscriptions it is for: `BusMessage.delivered_for` and `BusMessage.for_bus`.

A transport that receives one copy of a publish per matching subscription (MQTT 5, routed by subscription
identifier) names, on each copy, the subscriptions of this bus it is for, and marks the one copy that is
also the bus's own (freshness, events, on_message monitors). The bus hands a copy to exactly those
subscribers. A transport that sets neither (every other one) delivers to everyone, as before.

composebus's own copy of the contract, with no broker and no composeio; the real-broker tests live in
python/tests/test_mqtt_overlap_delivers_once.py.
"""
import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport


class _Copies(Transport):
    """A transport that hands the bus copies marked as an identifier-routing transport marks them."""

    def __init__(self):
        super().__init__(transport_id="copies")
        self.alls: list = []
        self.narrowed: list = []

    def send(self, m):
        pass

    def subscribe(self, ns, cb):
        pass

    def subscribe_all(self, cb):
        self.alls.append(cb)

    def unsubscribe(self, ns, cb):
        pass

    def unsubscribe_pattern(self, pattern):
        self.narrowed.append(pattern)

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True

    def deliver(self, ns, value, delivered_for=None, for_bus=True, mtype=MessageType.STATE):
        m = BusMessage(namespace=ns, type=mtype, value=value, source="far", scope="global",
                       event_type="press" if mtype is MessageType.EVENT else "")
        m.delivered_for, m.for_bus = delivered_for, for_bus
        for cb in self.alls:
            cb(m)


def _bus():
    t = _Copies()
    bus = ComposeIOBus("rx", global_transport=t)
    got = {"receipts": [], "fam/*": [], "*": [], "monitor": [], "events": [], "changes": []}
    bus.subscribe_receipts("fam/x", lambda m: got["receipts"].append(m.value))
    bus.subscribe("fam/x", lambda ns, new, old=None: got["changes"].append(new))
    bus.subscribe_events("fam/x", lambda ns, et, data: got["events"].append(et))
    bus.subscribe_pattern("fam/*", lambda ns, new, old=None: got["fam/*"].append(new))
    bus.subscribe_pattern("*", lambda ns, new, old=None: got["*"].append(new))
    bus.on_message(lambda m: got["monitor"].append(m.value))
    bus.start(announce_time=False)
    return bus, t, got


def test_one_copy_per_subscription_reaches_each_subscriber_once():
    bus, t, got = _bus()
    try:
        t.deliver("fam/x", 1, frozenset({"fam/x"}), True)
        t.deliver("fam/x", 1, frozenset({"fam/*"}), False)
        t.deliver("fam/x", 1, frozenset({"*"}), False)
        assert got == {"receipts": [1], "fam/*": [1], "*": [1], "monitor": [1], "events": [],
                       "changes": [1]}, got
        assert bus.get_state("fam/x") == 1
    finally:
        bus.stop()


def test_a_copy_for_a_new_subscription_reaches_only_its_subscribers():
    """A retained value the broker sent again for a pattern just made: the pattern gets it; the
    receipts subscriber, the monitor and the change subscriber do not get it twice."""
    bus, t, got = _bus()
    try:
        t.deliver("fam/x", 1, frozenset({"fam/x"}), True)
        for v in got.values():
            v.clear()
        t.deliver("fam/x", 1, frozenset({"*"}), False)
        assert got == {"receipts": [], "fam/*": [], "*": [1], "monitor": [], "events": [],
                       "changes": []}, got
    finally:
        bus.stop()


def test_an_event_reaches_its_subscribers_and_the_monitor_from_the_bus_copy_only():
    bus, t, got = _bus()
    try:
        t.deliver("fam/x", None, frozenset({"fam/*"}), True, MessageType.EVENT)
        t.deliver("fam/x", None, frozenset({"fam/x"}), False, MessageType.EVENT)
        assert got["events"] == ["press"] and got["monitor"] == [None], got
    finally:
        bus.stop()


def test_a_copy_with_no_marks_goes_to_everyone_as_before():
    """Control: the default (None, True) is every other transport's delivery."""
    bus, t, got = _bus()
    try:
        t.deliver("fam/x", 2)
        assert got == {"receipts": [2], "fam/*": [2], "*": [2], "monitor": [2], "events": [],
                       "changes": [2]}, got
    finally:
        bus.stop()


def test_a_pattern_subscriber_leaving_tells_the_transport_nothing_and_is_called_no_more():
    """As on main (abb0255): `unsubscribe_pattern` takes the subscription off the bus's own list and
    tells no transport, so its broker filter stays. A copy for the pattern then reaches the subscribers
    still on the list, and none once the last has left."""
    bus, t, _ = _bus()
    try:
        first_got, second_got = [], []
        first = lambda ns, new, old=None: first_got.append(new)
        second = lambda ns, new, old=None: second_got.append(new)
        bus.subscribe_pattern("a/*", first)
        bus.subscribe_pattern("a/*", second)
        bus.unsubscribe_pattern("a/*", first)
        t.deliver("a/x", 1, frozenset({"a/*"}), True)
        assert (first_got, second_got) == ([], [1]), (first_got, second_got)
        bus.unsubscribe_pattern("a/*", second)
        bus.unsubscribe_pattern("a/*", second)            # not subscribed: a no-op
        t.deliver("a/x", 2, frozenset({"a/*"}), True)
        assert (first_got, second_got) == ([], [1]), (first_got, second_got)
        assert t.narrowed == [], f"the transport was told to narrow: {t.narrowed}"
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# `old` over overlapping subscriptions: each pattern subscription is given the value IT last saw
# --------------------------------------------------------------------------- #
def _old_bus(patterns, exact=True):
    """A bus holding change subscriptions of `fam/x` (when `exact`) and `patterns`, recording what each
    pattern subscriber is called with for `fam/x`."""
    t = _Copies()
    bus = ComposeIOBus("rx-old", global_transport=t)
    got = {p: [] for p in patterns}
    if exact:
        bus.subscribe("fam/x", lambda ns, new, old=None: None)
    for p in patterns:
        bus.subscribe_pattern(p, lambda ns, new, old=None, p=p: got[p].append((new, old))
                              if ns == "fam/x" else None)
    bus.start(announce_time=False)
    return bus, t, got


def _copies_of(t, value, order):
    """One publish as an identifier-routing transport hands it over: one copy per filter, in `order`
    (each a key of the bus subscription the copy is for), the first one the bus's own."""
    for i, key in enumerate(order):
        t.deliver("fam/x", value, frozenset({key}), i == 0)


@pytest.mark.parametrize("order", [("fam/x", "fam/*"), ("fam/*", "fam/x"),
                                   ("fam/x", "fam/*", "*"), ("*", "fam/x", "fam/*")],
                         ids=lambda o: "-then-".join(o))
def test_a_pattern_subscriber_is_given_its_own_last_value_as_old_whichever_copy_comes_first(order):
    """Main (abb0255) called a pattern subscriber with the value the name held before each copy; with
    one copy per subscription, the copy of another filter has already set the name, so `old` would be
    the new value. Each pattern subscription is given the value IT last saw: after a retained 1, the
    publishes 2, 3, 3, 4 are (2, 1), (3, 2), (3, 3), (4, 3), so a consumer acting on new != old sees
    2, 3 and 4."""
    patterns = [k for k in order if k != "fam/x"]
    bus, t, got = _old_bus(patterns)
    try:
        _copies_of(t, 1, order)
        for p in patterns:
            got[p].clear()
        for v in (2, 3, 3, 4):
            _copies_of(t, v, order)
        for p in patterns:
            assert got[p] == [(2, 1), (3, 2), (3, 3), (4, 3)], (p, got[p])
            assert [new for new, old in got[p] if new != old] == [2, 3, 4], (p, got[p])
    finally:
        bus.stop()


@pytest.mark.parametrize("order", [("fam/x", "fam/*"), ("fam/*", "fam/x")],
                         ids=lambda o: "-then-".join(o))
def test_every_callback_of_one_pattern_is_given_the_value_it_last_saw_as_old(order):
    """Two callbacks on ONE pattern share its subscription, so each is given, as `old`, the value IT
    last saw, over a run of remote copies (one per filter, in `order`) and local publishes of the one
    name. A change never reaches either callback as new == old. After a retained 1: remote 2, local 3,
    remote 3, remote 4, local 4, local 5, remote 6 are (2, 1), (3, 2), (3, 3), (4, 3), (4, 4), (5, 4),
    (6, 5) for both."""
    t = _Copies()
    bus = ComposeIOBus("rx-two", global_transport=t)
    got: dict = {"first": [], "second": []}
    bus.subscribe("fam/x", lambda ns, new, old=None: None)
    for key in got:
        bus.subscribe_pattern("fam/*", lambda ns, new, old=None, key=key: got[key].append((new, old)))
    bus.start(announce_time=False)
    try:
        _copies_of(t, 1, order)
        for calls in got.values():
            calls.clear()
        for where, v in (("remote", 2), ("local", 3), ("remote", 3), ("remote", 4),
                         ("local", 4), ("local", 5), ("remote", 6)):
            if where == "remote":
                _copies_of(t, v, order)
            else:
                bus.publish_state("fam/x", v)
        expected = [(2, 1), (3, 2), (3, 3), (4, 3), (4, 4), (5, 4), (6, 5)]
        for key, calls in got.items():
            assert calls == expected, (key, calls)
            last = [1] + [new for new, _old in calls[:-1]]
            assert [old for _new, old in calls] == last, (key, calls)
            assert [new for new, old in calls if new != old] == [2, 3, 4, 5, 6], (key, calls)
    finally:
        bus.stop()


def test_control_a_pattern_alone_and_a_copy_with_no_marks_are_given_the_value_the_name_held():
    """Controls: with no overlap (one copy per publish) and with a transport that sets no marks, `old`
    is the value the name held before the copy, as on main."""
    for exact, marked in ((False, True), (True, False)):
        bus, t, got = _old_bus(["fam/*"], exact=exact)
        try:
            for v in (1, 2, 3, 3, 4):
                if marked:
                    t.deliver("fam/x", v, frozenset({"fam/*"}), True)
                else:
                    t.deliver("fam/x", v)
            assert got["fam/*"] == [(1, None), (2, 1), (3, 2), (3, 3), (4, 3)], (exact, marked, got)
        finally:
            bus.stop()


def test_a_pattern_subscribed_again_is_given_the_value_the_name_held_not_one_from_before():
    """What a pattern subscription last saw is forgotten when its last subscriber leaves: one that
    subscribes the pattern again is given, for its first copy, the value the name held, as on main."""
    bus, t, got = _old_bus(["fam/*"])
    try:
        _copies_of(t, 1, ("fam/x", "fam/*"))
        t.deliver("fam/x", 2, frozenset({"fam/x"}), True)        # its pattern copy never came
        cb = bus._pattern_subs[0][1]
        bus.unsubscribe_pattern("fam/*", cb)
        again: list = []
        bus.subscribe_pattern("fam/*", lambda ns, new, old=None: again.append((new, old)))
        _copies_of(t, 3, ("fam/*", "fam/x"))
        assert again == [(3, 2)], again
    finally:
        bus.stop()
