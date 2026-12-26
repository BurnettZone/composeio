"""`subscribe_receipts`: every STATE receipt on one exact name, after the retained-command drop
([SPEC:CXC-INTENT-DELIVERY] [REQ-BUS-RECEIPT-SUBSCRIPTION]; [CXC-PS-DELIVERY], [CXC-CBK-COMMAND-NAMESPACE]).

composebus's own copy of the contract, with no broker and no composeio: a local publish, a delivery by
a transport that is not MQTT, and a retained copy on a declared command. The real-broker scenarios live in
python/tests/test_bus_receipt_subscription.py.
"""
import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport

NS = "unit/strip/goto"


class _Rec(Transport):
    """A transport that is not MQTT and can hand the bus a message."""

    def __init__(self):
        super().__init__(transport_id="rec")
        self.alls: list = []
        self.subscribed: list = []

    def send(self, m):
        pass

    def subscribe(self, ns, cb):
        self.subscribed.append(ns)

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

    def deliver(self, value, *, retained=False, mtype=MessageType.STATE):
        m = BusMessage(namespace=NS, type=mtype, value=value, source="far", scope="global")
        m.retained = retained
        for cb in self.alls:
            cb(m)


def test_every_receipt_local_and_delivered_and_subscribe_stays_on_change():
    t = _Rec()
    bus = ComposeIOBus("rx", global_transport=t)
    changes, got = [], []
    bus.subscribe(NS, lambda ns, new, old=None: changes.append(new))
    bus.subscribe_receipts(NS, got.append)
    assert NS in t.subscribed, "the transport was not asked to deliver the name"
    bus.start(announce_time=False)
    for _ in range(3):
        bus.publish_state(NS, 1, source="me")
    for _ in range(3):
        t.deliver(1)
    t.deliver(None, mtype=MessageType.EVENT)          # not a STATE: never a receipt
    assert [(m.value, m.source) for m in got] == [(1, "me")] * 3 + [(1, "far")] * 3
    assert all(isinstance(m, BusMessage) for m in got)
    assert changes == [1], "control: subscribe is called on change only"


def test_a_retained_command_never_reaches_it_and_a_live_one_does():
    t = _Rec()
    bus = ComposeIOBus("rx", global_transport=t)
    bus.declare_command(NS)
    got = []
    bus.subscribe_receipts(NS, got.append)
    bus.start(announce_time=False)
    t.deliver(2, retained=True)
    assert got == [] and bus.get_namespace(NS).retained_dropped == 1
    t.deliver(2)                                      # control: live
    assert [m.value for m in got] == [2]


def test_a_failing_callback_is_logged_and_the_next_still_runs():
    bus = ComposeIOBus("rx")
    got = []
    bus.subscribe_receipts(NS, lambda m: 1 / 0)
    bus.subscribe_receipts(NS, got.append)
    bus.publish_state(NS, 3, source="me")
    assert [m.value for m in got] == [3]


@pytest.mark.parametrize("name", ["a/*", "*", "a/*/b", "a/#", "+"])
def test_a_pattern_is_refused(name):
    bus = ComposeIOBus("rx")
    with pytest.raises(ValueError):
        bus.subscribe_receipts(name, lambda m: None)
    assert name not in bus.namespaces


def test_unsubscribe_receipts_removes_one_callback_and_keeps_the_others():
    """`unsubscribe_receipts(name, cb)` removes that callback only; removing it again, or from a name
    never subscribed, is a no-op. Control: the other callback still gets every receipt."""
    bus = ComposeIOBus("unsub")
    gone: list = []
    kept: list = []
    bus.subscribe_receipts(NS, gone.append)
    bus.subscribe_receipts(NS, kept.append)
    bus.publish_state(NS, 1, source="agent")
    bus.unsubscribe_receipts(NS, gone.append)
    bus.unsubscribe_receipts(NS, gone.append)
    bus.unsubscribe_receipts("unit/never", gone.append)
    bus.publish_state(NS, 1, source="agent")
    assert [m.value for m in gone] == [1]
    assert [m.value for m in kept] == [1, 1]
