"""A later subscriber is handed nothing at the join, as on main ([SPEC:CXC-INTENT-DELIVERY]).

A subscriber that joins a name or pattern the bus already subscribes (a second consumer, one that returns
after `unsubscribe_receipts`, one of a name with no subscriber on a bus with no transport) gets the
deliveries from its subscription on, and nothing at the join: the bus keeps no value to hand it and
replays nothing. `subscribe`, `subscribe_receipts` and `subscribe_pattern` return False. A caller that
wants the current value reads `get_state`, which holds the last value the bus accepted (the render engine
seeds a hot-added widget that way).

composebus's own copy of the rule, with no broker: `_Far` answers as an MQTT broker link does, subscribing
a name or pattern once. Each test has a control: the next delivery after the join reaches the later
subscriber, so a subscriber that is never called at all cannot pass. The real-broker tests are in
python/tests/test_mqtt_later_subscriber_as_on_main.py.
"""
import time

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport

#: How long a test waits for a value that must NOT come. A value handed over at the join (inside the
#: subscribe call, or on another thread soon after it) shows up in that time; on a slow machine a late one
#: could be missed, so a slow run can pass a regression, never fail a correct build.
QUIET_S = 0.3


class _Far(Transport):
    """A transport that, like an MQTT broker link, subscribes each name or pattern once."""

    def __init__(self):
        super().__init__(transport_id="far")
        self.alls: list = []
        self.names: list = []

    def send(self, m):
        pass

    def subscribe(self, ns, cb):
        if ns not in self.names:
            self.names.append(ns)

    def subscribe_pattern(self, pattern):
        self.subscribe(pattern, None)

    def subscribe_all(self, cb):
        self.alls.append(cb)

    def unsubscribe(self, ns, cb):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    @property
    def is_connected(self):
        return True

    def deliver(self, ns, value, retained=False):
        """One copy of `ns = value` from the far side."""
        m = BusMessage(namespace=ns, type=MessageType.STATE, value=value, source="far",
                       scope="global", sequence=3)
        m.retained = retained
        for cb in self.alls:
            cb(m)


def _bus():
    t = _Far()
    bus = ComposeIOBus("rx", global_transport=t)
    bus.start(announce_time=False)
    return bus, t


def test_a_later_receipts_subscriber_is_handed_nothing_and_gets_the_next_delivery():
    bus, t = _bus()
    try:
        first, second = [], []
        assert bus.subscribe_receipts("fam/x", first.append) is False
        t.deliver("fam/x", 7, retained=True)
        assert bus.subscribe_receipts("fam/x", second.append) is False
        assert second == [], "handed a value inside subscribe_receipts"
        time.sleep(QUIET_S)
        assert second == [], f"handed a value after the join: {[(m.value, m.retained) for m in second]}"
        assert bus.get_state("fam/x") == 7, "premise: the bus holds the value a caller can seed from"
        t.deliver("fam/x", 8)
        assert [m.value for m in first] == [7, 8] and [m.value for m in second] == [8], \
            "control: the next delivery reaches both, once"
    finally:
        bus.stop()


def test_a_later_change_or_pattern_subscriber_is_handed_nothing_and_gets_the_next_change():
    bus, t = _bus()
    try:
        bus.subscribe("fam/x", lambda *a: None)
        bus.subscribe_pattern("fam/*", lambda *a: None)
        t.deliver("fam/x", 7, retained=True)
        changes, family = [], []
        assert bus.subscribe("fam/x", lambda ns, new, old=None: changes.append((new, old))) is False
        assert bus.subscribe_pattern("fam/*", lambda ns, new, old=None: family.append((ns, new, old))) is False
        time.sleep(QUIET_S)
        assert (changes, family) == ([], []), f"handed a value at the join: {changes}, {family}"
        t.deliver("fam/x", 8)
        assert changes == [(8, 7)] and family == [("fam/x", 8, 7)], \
            f"control: the next change reaches both, once: {changes}, {family}"
        assert t.names == ["fam/x", "fam/*"], f"a name or pattern was subscribed again: {t.names}"
    finally:
        bus.stop()


def test_a_receipts_subscriber_that_returns_after_unsubscribing_is_handed_nothing():
    """A plug-in reload: its receipts callback is removed (the name stays subscribed) and a new one is
    subscribed."""
    bus, t = _bus()
    try:
        first, second = [], []
        bus.subscribe_receipts("fam/r", first.append)
        t.deliver("fam/r", 7, retained=True)
        bus.unsubscribe_receipts("fam/r", first.append)
        assert bus.subscribe_receipts("fam/r", second.append) is False
        time.sleep(QUIET_S)
        assert second == [], [m.value for m in second]
        t.deliver("fam/r", 8)
        assert [m.value for m in second] == [8] and [m.value for m in first] == [7]
    finally:
        bus.stop()


def test_in_process_a_later_subscriber_is_handed_nothing_and_get_state_holds_the_value():
    """No transport: the bus hands a later subscriber nothing either; `get_state` is the seed."""
    bus = ComposeIOBus("in-process")
    try:
        bus.publish_state("own/x", 4, source="me")
        first, later, changes = [], [], []
        assert bus.subscribe_receipts("own/x", first.append) is False
        assert bus.subscribe_receipts("own/x", later.append) is False
        assert bus.subscribe("own/x", lambda ns, new, old=None: changes.append((new, old))) is False
        time.sleep(QUIET_S)
        assert (first, later, changes) == ([], [], []), (first, later, changes)
        assert bus.get_state("own/x") == 4
        bus.publish_state("own/x", 5, source="me")
        assert [m.value for m in later] == [5] and changes == [(5, 4)], "control: the next publish"
    finally:
        bus.stop()
