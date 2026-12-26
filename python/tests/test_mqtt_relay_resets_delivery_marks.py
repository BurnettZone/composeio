"""A message a bus received over MQTT, relayed or forwarded to another bus, reaches every subscriber
there ([SPEC:CXC-INTENT-DELIVERY]).

The MQTT transport marks each arrived copy with the subscriptions of ITS bus the copy is for
(`BusMessage.delivered_for`) and whether it is that bus's own copy (`for_bus`). Those marks mean
something only on that bus. Bus A receives `fam/x` over a REAL mosquitto on 127.0.0.1 and hands each
STATE message to bus R, which shares a `LocalTransport` with bus B: either as a naive relay
(`R.send_message(m)` from A's on_message callback) or through the bridge's republish
(`R.forward(m, "mir/x")`). B holds receipts, on-change, a family pattern and `*` on the name, and a
monitor. Each must get both publishes, whatever A itself subscribed (`*`, `fam/*` or the exact name).
"""
from __future__ import annotations

import time

import pytest

from composebus.bus import ComposeIOBus, LocalTransport
from composebus.namespace import Scope
from composebus.transport import MessageType

from .test_mqtt_overlap_delivers_once import _bus, _wait, broker  # noqa: F401  (a fixture)

A_SUBSCRIBES = {
    "star": lambda a: a.subscribe_pattern("*", lambda *x: None),
    "family": lambda a: a.subscribe_pattern("fam/*", lambda *x: None),
    "exact": lambda a: a.subscribe("fam/x", lambda *x: None),
}


def _watch(b, name):
    got = {"receipts": [], "change": [], "family": [], "*": [], "monitor": []}
    b.subscribe_receipts(name, lambda m: got["receipts"].append(m.value))
    b.subscribe(name, lambda ns, new, old=None: got["change"].append(new))
    b.subscribe_pattern(name.split("/")[0] + "/*", lambda ns, new, old=None: got["family"].append(new))
    b.subscribe_pattern("*", lambda ns, new, old=None: got["*"].append(new) if ns == name else None)
    b.on_message(lambda m: got["monitor"].append(m.value) if m.namespace == name else None)
    return got


@pytest.mark.parametrize("how", ["send_message", "forward"])
@pytest.mark.parametrize("a_subscribes", sorted(A_SUBSCRIBES))
def test_a_relayed_or_forwarded_message_reaches_every_subscriber_of_the_next_bus(broker, how,
                                                                                  a_subscribes):
    pub, _ = _bus(broker.port, f"pub-{how}-{a_subscribes}")
    a, _ = _bus(broker.port, f"a-{how}-{a_subscribes}")
    link = LocalTransport()
    r = ComposeIOBus("r", local_transport=link)
    b = ComposeIOBus("b", local_transport=link)
    dst = "fam/x" if how == "send_message" else "mir/x"
    got = _watch(b, dst)
    relayed: list = []

    def relay(m):
        if m.namespace == "fam/x" and m.type == MessageType.STATE:
            relayed.append(m.value)
            r.send_message(m) if how == "send_message" else r.forward(m, "mir/x")
    a.on_message(relay)
    A_SUBSCRIBES[a_subscribes](a)
    r.start(announce_time=False)
    b.start(announce_time=False)
    try:
        pub.register_namespace("fam/x", "json", scope=Scope.GLOBAL)
        time.sleep(0.5)
        for v in (41, 42):
            pub.publish_state("fam/x", v, source="agent")
            time.sleep(0.2)
        assert _wait(lambda: relayed == [41, 42], 5), f"premise: A relayed {relayed}"
        time.sleep(0.3)
        assert got == {k: [41, 42] for k in got}, f"{how}, A on {a_subscribes}: B got {got}"
    finally:
        for bus in (pub, a, r, b):
            bus.stop()
