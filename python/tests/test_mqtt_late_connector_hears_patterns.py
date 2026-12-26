"""A pattern subscribed before its MQTT connector was attached hears that connector's traffic
([SPEC:CXC-INTENT-DELIVERY]).

The MQTT transport routes every copy by its subscription identifier to the subscriptions of the filter it
was sent for (`BusMessage.delivered_for`). A pattern the transport was never asked for has no filter, so no
copy is ever for it: it would hear nothing, not even the names other subscriptions bring in (on main, which
routed by name, it heard those). So a connector attached to the bus later is told every pattern subscription
the bus already holds. Patterns are never unsubscribed at the broker (as on main): when the earlier
subscriber leaves, a later one keeps hearing, and the filter stays after the last leaves. Runs against a
REAL mosquitto on 127.0.0.1 (skipped, saying so, without one).
"""
from __future__ import annotations

import time

from composebus.bus import ComposeIOBus
from composebus.namespace import Scope

from .test_mqtt_overlap_delivers_once import _bus, _wait, broker  # noqa: F401  (a fixture)


def _publisher(port, name="pub"):
    pub, t = _bus(port, name)

    def put(ns, value):
        pub.register_namespace(ns, "json", scope=Scope.GLOBAL)
        pub.publish_state(ns, value, source="agent")
    return pub, t, put


def test_a_pattern_subscribed_before_its_connector_was_attached_hears_it(broker):
    """Subscribe `fam/*` (A) on a bus with no MQTT leg; attach and start one: A hears 1. Subscribe
    `fam/*` (B); A leaves: B hears 2 and 3, A nothing more. B leaves: the filter stays, as on main."""
    from composeio.transport_mqtt import MQTTTransport
    pub, _, put = _publisher(broker.port)
    b = ComposeIOBus("rx-late-attach")
    b.start(announce_time=False)
    t = MQTTTransport(broker="127.0.0.1", port=broker.port, client_id="rx-late-attach")
    try:
        early: list = []
        got: list = []

        def a(n, v, o=None):
            early.append(v)

        def keep(n, v, o=None):
            got.append(v)
        b.subscribe_pattern("fam/*", a)
        b.attach_connector(t, "global")
        t.start()
        assert _wait(lambda: t.is_connected, 10)
        assert _wait(lambda: not t._routes().pending, 5), "premise: a SUBSCRIBE was never acknowledged"
        put("fam/x", 1)
        assert _wait(lambda: early, 5), "the pattern subscribed before the attach heard nothing"
        b.subscribe_pattern("fam/*", keep)
        b.unsubscribe_pattern("fam/*", a)
        time.sleep(0.3)
        put("fam/x", 2)
        put("fam/x", 3)
        assert _wait(lambda: got[-1:] == [3], 3), got
        time.sleep(0.3)
        assert (early, got) == ([1], [2, 3]), (early, got)
        b.unsubscribe_pattern("fam/*", keep)
        assert sorted(t._pattern_topics) == ["composeio/+/fam/#"], "the filter was dropped"
    finally:
        b.stop()
        t.stop()
        pub.stop()
