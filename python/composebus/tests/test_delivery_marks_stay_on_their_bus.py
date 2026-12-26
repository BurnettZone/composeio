"""`delivered_for` and `for_bus` mean something only on the bus whose transport set them.

They name the subscriptions of the RECEIVING bus a copy is for. A copy that bus relays (`send_message`
from an on_message callback), forwards (`forward`) or hands to a bridge (`with_gateway`) is a new
delivery for every subscriber of the next bus, so each re-send path resets both: `delivered_for` None,
`for_bus` True. Were they carried, the next bus would filter its own subscribers by the first bus's
subscriptions and lose the instruction receipts its subscribers are owed.

composebus's own copy of the rule, with no broker; the real-broker relay and forward tests live in
python/tests/test_mqtt_relay_resets_delivery_marks.py.
"""
import pytest

from composebus.bus import ComposeIOBus, LocalTransport
from composebus.transport import BusMessage, MessageType, with_gateway


def _marked(ns="fam/x", value=41):
    m = BusMessage(namespace=ns, type=MessageType.STATE, value=value, source="far", scope="global",
                   sequence=9)
    m.delivered_for, m.for_bus = frozenset({"other/*"}), False
    return m


def _next_bus(link, name):
    b = ComposeIOBus("b", local_transport=link)
    got = {"receipts": [], "change": [], "pattern": [], "*": [], "monitor": []}
    b.subscribe_receipts(name, lambda m: got["receipts"].append(m.value))
    b.subscribe(name, lambda ns, new, old=None: got["change"].append(new))
    b.subscribe_pattern(name.split("/")[0] + "/*", lambda ns, new, old=None: got["pattern"].append(new))
    b.subscribe_pattern("*", lambda ns, new, old=None: got["*"].append(new) if ns == name else None)
    b.on_message(lambda m: got["monitor"].append(m.value) if m.namespace == name else None)
    return b, got


@pytest.mark.parametrize("how", ["send_message", "forward"])
def test_a_relayed_or_forwarded_copy_reaches_every_subscriber_of_the_next_bus(how):
    link = LocalTransport()
    relay = ComposeIOBus("r", local_transport=link)
    dst = "fam/x" if how == "send_message" else "mir/x"
    b, got = _next_bus(link, dst)
    seen: list = []
    b.on_message(lambda m: seen.append((m.delivered_for, m.for_bus)) if m.namespace == dst else None)
    relay.start(announce_time=False)
    b.start(announce_time=False)
    try:
        m = _marked()
        if how == "send_message":
            relay.send_message(m)
        else:
            relay.forward(m, "mir/x")
        assert got == {k: [41] for k in got}, got
        assert seen == [(None, True)], seen
        assert (m.delivered_for, m.for_bus) == (frozenset({"other/*"}), False), \
            "the caller's message was written"
    finally:
        relay.stop()
        b.stop()


def test_with_gateway_hands_a_bridge_an_unmarked_copy():
    m = _marked()
    out = with_gateway(m, "gw1")
    assert (out.delivered_for, out.for_bus, out.gw) == (None, True, "gw1")
    assert (m.delivered_for, m.for_bus) == (frozenset({"other/*"}), False)
