"""A pattern subscriber is called with the value IT last saw as `old`, also where an exact name and the
pattern (or `*`) overlap ([SPEC:CXC-INTENT-DELIVERY], [CXC-PS-DELIVERY]).

Over overlapping filters the broker sends one copy of a publish per filter. The exact name's copy sets the
name's value and is not for the pattern (`BusMessage.delivered_for`); the pattern's copy then finds the new
value already there. Main (abb0255), which handed every copy to every subscriber, called the pattern
subscriber twice per publish: first with the value from before the publish as `old`, then with `old` equal
to `new`. This branch calls it once, with main's first `old`.

Measured on main against mosquitto 2.1.2, publishes 2, 3, 3, 4 after a retained 1: the pattern subscriber
gets (2,1) (2,2) (3,2) (3,3) (3,3) (3,3) (4,3) (4,4), so a consumer acting on new != old sees 2, 3, 4. Here:
(2,1) (3,2) (3,3) (4,3), and the same 2, 3, 4. Runs against a REAL mosquitto on 127.0.0.1 (skipped, saying
so, without one).
"""
from __future__ import annotations

import time

import pytest

from composebus.namespace import Scope

from .test_mqtt_overlap_delivers_once import _bus, _retain, _wait, broker  # noqa: F401  (a fixture)

ORDERS = (("pattern",), ("pattern", "exact"), ("exact", "pattern"), ("exact", "star"))


@pytest.mark.parametrize("order", ORDERS, ids=lambda o: "-then-".join(o))
def test_a_live_change_reaches_the_pattern_subscriber_with_the_value_it_last_saw(broker, order):
    name = f"old{'-'.join(order)}/x"
    _retain(broker.port, [(name, 1)])
    sub, t = _bus(broker.port, f"old-sub-{'-'.join(order)}")
    pub, _ = _bus(broker.port, f"old-pub-{'-'.join(order)}")
    got: list = []
    # the retained 1 is the premise, not the subject: its copies (one per filter, however late) are not recorded
    cb = lambda ns, new, old=None: got.append((new, old)) if ns == name and new != 1 else None
    try:
        for kind in order:
            if kind == "exact":
                sub.subscribe(name, lambda *a: None)
            elif kind == "pattern":
                sub.subscribe_pattern(name.split("/")[0] + "/*", cb)
            else:
                sub.subscribe_pattern("*", cb)
            assert _wait(lambda: not t._routes().pending, 5), "premise: a SUBSCRIBE was never acknowledged"
        assert _wait(lambda: sub.get_state(name) == 1, 5), "premise: the retained 1 never arrived"
        pub.register_namespace(name, "json", scope=Scope.GLOBAL)
        for v in (2, 3, 3, 4):
            pub.publish_state(name, v, source="agent")
            assert _wait(lambda v=v: got[-1:] and got[-1][0] == v, 5), f"{v} never arrived: {got}"
            time.sleep(0.2)
        time.sleep(0.3)
        assert got == [(2, 1), (3, 2), (3, 3), (4, 3)], f"{order}: the pattern subscriber got {got}"
        assert [new for new, old in got if new != old] == [2, 3, 4], got
    finally:
        pub.stop()
        sub.stop()
