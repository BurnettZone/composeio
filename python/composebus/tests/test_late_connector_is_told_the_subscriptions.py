"""A connector attached after a subscription is told it, exact names as well as patterns ([SPEC:CXC-INTENT-DELIVERY]).

`attach_connector` (and every connector-list change) tells an external connector new to the bus what a subscription
made after the attach would have told it: `subscribe_pattern` for each pattern subscription, and `subscribe` for each
exact name that has a change, event or receipt subscriber. A transport that routes each copy to the subscriptions it
was sent for (MQTT 5) sends a name it was never asked for no copy of its own, so without this an exact subscriber made
before the attach is called by no copy, or only by a pattern's.

composebus's own copy of the rule, with no broker and no composeio: a transport that records what it is told. The
real-broker test is python/tests/test_mqtt_late_connector_hears_exact_names.py.
"""
from composebus.bus import ComposeIOBus
from composebus.transport import Transport


class _Told(Transport):
    """An external transport that records every subscribe and subscribe_pattern it is given."""

    def __init__(self, tid):
        super().__init__(transport_id=tid)
        self.names: list = []
        self.patterns: list = []

    def send(self, m):
        pass

    def subscribe(self, ns, cb):
        self.names.append(ns)

    def subscribe_pattern(self, pattern):
        self.patterns.append(pattern)

    def subscribe_all(self, cb):
        pass

    def unsubscribe(self, ns, cb):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True


def _subscribed_bus():
    """A bus with no external connector, holding one subscription of each kind and two names without a subscriber."""
    bus = ComposeIOBus("told")
    bus.subscribe("a/change", lambda ns, new, old=None: None)
    bus.subscribe_events("a/event", lambda ns, et, data: None)
    bus.subscribe_receipts("a/receipt", lambda m: None)
    gone = lambda m: None  # noqa: E731
    bus.subscribe_receipts("a/gone", gone)
    bus.unsubscribe_receipts("a/gone", gone)
    bus.ensure_namespace("a/none")
    bus.subscribe_pattern("fam/*", lambda ns, new, old=None: None)
    return bus


def test_a_connector_attached_later_is_told_every_exact_name_with_a_subscriber():
    """Each exact name with a change, event or receipt subscriber is told to the new connector, and the pattern; a name
    whose last subscriber left, and one that never had one, are not."""
    bus = _subscribed_bus()
    t = _Told("late")
    bus.attach_connector(t, "global")
    assert sorted(t.names) == ["a/change", "a/event", "a/receipt"], t.names
    assert t.patterns == ["fam/*"], t.patterns


def test_a_connector_attached_before_is_not_told_again_at_the_next_attach():
    """The second attach tells the new connector only; the first one keeps what it was told once."""
    bus = _subscribed_bus()
    first, second = _Told("first"), _Told("second")
    bus.attach_connector(first, "global")
    told = (list(first.names), list(first.patterns))
    bus.attach_connector(second, "remote")
    assert (first.names, first.patterns) == told, (first.names, first.patterns)
    assert sorted(second.names) == ["a/change", "a/event", "a/receipt"], second.names


def test_a_subscription_made_after_the_attach_is_told_once_as_before():
    """After the attach the bus's own subscribe tells the connector, once per call, as before this rule."""
    bus = ComposeIOBus("told-after")
    t = _Told("late")
    bus.attach_connector(t, "global")
    assert (t.names, t.patterns) == ([], [])
    bus.subscribe("b/x", lambda ns, new, old=None: None)
    bus.subscribe_receipts("b/y", lambda m: None)
    assert t.names == ["b/x", "b/y"], t.names


def test_a_started_bus_tells_a_connector_attached_to_it():
    """The same on a started bus (an operator's late attach): the new connector is told the exact names."""
    bus = _subscribed_bus()
    bus.start(announce_time=False)
    try:
        t = _Told("late-started")
        bus.attach_connector(t, "global")
        assert sorted(t.names) == ["a/change", "a/event", "a/receipt"], t.names
    finally:
        bus.stop()
