"""A pattern's broker filter is never unsubscribed, as on main (abb0255) ([SPEC:CXC-INTENT-DELIVERY]).

When the last subscriber of a pattern leaves, the bus stops calling it (its own list) and the MQTT
transport sends no UNSUBSCRIBE: the filter stays live for the connection, and it is subscribed again at
each CONNACK, as every filter is. So a pattern subscribed again needs no new filter and is sent no
retained copy, as on main, and `_bus/*` can never take away the transport's own `composeio/+/_bus/#`.

The values pinned below are main's, measured on abb0255 against mosquitto 2.1.2. Runs against a REAL
mosquitto on 127.0.0.1 (skipped, saying so, without one); every UNSUBSCRIBE paho is asked for is counted,
so "none was sent" is a measurement, not an assumption.
"""
from __future__ import annotations

import time

from composebus.namespace import Scope

from .test_mqtt_overlap_delivers_once import _bus, _connected, _retain, _wait, broker  # noqa: F401

#: How long a test waits for a copy that must NOT come; a slow run can miss a late one (pass a regression),
#: never fail a correct build.
QUIET_S = 0.8


def _counting(transport):
    """-> (the composeio/ SUBSCRIBEs, the UNSUBSCRIBEs) the transport sends from now on."""
    subs, unsubs = [], []
    inner_sub, client = transport._sub, transport._client
    inner_unsub = client.unsubscribe

    def sub(c, topic, options, properties=None):
        subs.append(topic)
        return inner_sub(c, topic, options, properties)

    def unsub(topic, *a, **k):
        unsubs.append(topic)
        return inner_unsub(topic, *a, **k)
    transport._sub = sub
    client.unsubscribe = unsub
    return subs, unsubs


def _publisher(port, name):
    pub, _ = _bus(port, name)

    def put(ns, value):
        pub.register_namespace(ns, "json", scope=Scope.GLOBAL)
        pub.publish_state(ns, value, source="agent")
    return pub, put


def test_star_subscribed_three_times_over_twenty_retained_names_is_sent_them_once(broker):
    """Composer's discovery subscribes `*`, unsubscribes it, and subscribes it again. Main: 20, 0, 0."""
    _retain(broker.port, [(f"wide/{i}", i) for i in range(20)])
    sub, t = _bus(broker.port, "wide-sub")
    subs, unsubs = _counting(t)
    counts = []
    try:
        for _ in range(3):
            seen: list = []
            cb = lambda ns, new, old=None, seen=seen: seen.append(ns) if ns.startswith("wide/") else None
            sub.subscribe_pattern("*", cb)
            if not counts:
                assert _wait(lambda: len(seen) >= 20, 5), f"premise: the first '*' got {len(seen)} of 20"
            time.sleep(QUIET_S)
            sub.unsubscribe_pattern("*", cb)
            counts.append(len(seen))
        assert counts == [20, 0, 0], f"'*' was sent the retained names {counts} times; main: [20, 0, 0]"
        assert subs == ["composeio/#"], f"SUBSCRIBEs {subs}; main sends one"
        assert unsubs == [], f"an UNSUBSCRIBE was sent: {unsubs}"
    finally:
        sub.stop()


def test_a_retained_instruction_is_not_delivered_again_when_its_pattern_is_subscribed_again(broker):
    """A value its publisher did not declare a command (so it is retained), acted on by a pattern
    subscriber that then leaves (a plug-in stopped); the pattern subscribed again is not sent it."""
    _retain(broker.port, [("act/x", 7)])
    sub, t = _bus(broker.port, "act-sub")
    pub, put = _publisher(broker.port, "act-pub")
    subs, unsubs = _counting(t)
    first, again = [], []
    try:
        leaving = lambda ns, new, old=None: first.append(new) if ns == "act/x" else None
        sub.subscribe_pattern("act/*", leaving)
        assert _wait(lambda: first == [7], 5), first
        put("act/x", {"do": "reboot"})
        assert _wait(lambda: first[-1:] == [{"do": "reboot"}], 5), first
        sub.unsubscribe_pattern("act/*", leaving)
        time.sleep(0.3)
        sub.subscribe_pattern("act/*", lambda ns, new, old=None: again.append(new))
        time.sleep(QUIET_S)
        assert again == [], f"the retained instruction was delivered again: {again}"
        assert first == [7, {"do": "reboot"}], first
        assert unsubs == [] and subs == ["composeio/+/act/#"], (subs, unsubs)
    finally:
        pub.stop()
        sub.stop()


def test_a_returning_pattern_subscriber_gets_the_next_publish_only(broker):
    """A plug-in reloaded: its pattern subscriber leaves and a new one subscribes. Main: nothing at the
    join, then (8, 7); the bus's monitor gets 7 once, then 8."""
    _retain(broker.port, [("back/x", 7)])
    sub, t = _bus(broker.port, "back-sub")
    pub, put = _publisher(broker.port, "back-pub")
    monitor, first, again = [], [], []
    sub.on_message(lambda m: monitor.append(m.value) if m.namespace == "back/x" else None)
    try:
        leaving = lambda ns, new, old=None: first.append((new, old))
        sub.subscribe_pattern("back/*", leaving)
        assert _wait(lambda: len(first) == 1, 5), first
        sub.unsubscribe_pattern("back/*", leaving)
        time.sleep(0.3)
        subs, unsubs = _counting(t)
        sub.subscribe_pattern("back/*", lambda ns, new, old=None: again.append((new, old)))
        time.sleep(QUIET_S)
        assert again == [], f"the returning subscriber was handed {again} at the join; main: nothing"
        put("back/x", 8)
        assert _wait(lambda: again, 5)
        time.sleep(0.3)
        assert again == [(8, 7)], again
        assert monitor == [7, 8], monitor
        assert (subs, unsubs) == ([], []), (subs, unsubs)
    finally:
        pub.stop()
        sub.stop()


def test_unsubscribing_bus_star_leaves_the_transports_own_infrastructure_filter(broker):
    """`_bus/*` maps to `composeio/+/_bus/#`, the filter the transport holds for the bus itself. Main
    sends no UNSUBSCRIBE, so the bus still hears `_bus/` after the pattern's subscriber leaves."""
    sub, t = _bus(broker.port, "infra-sub")
    pub, put = _publisher(broker.port, "infra-pub")
    subs, unsubs = _counting(t)
    heard: list = []
    try:
        cb = lambda *a: None
        sub.subscribe_pattern("_bus/*", cb)
        time.sleep(0.3)
        sub.unsubscribe_pattern("_bus/*", cb)
        time.sleep(0.3)
        sub.on_message(lambda m: heard.append(m.namespace) if m.namespace.startswith("_bus/qa") else None)
        put("_bus/qa/ping", 1)
        assert _wait(lambda: heard, 5), "the bus went deaf to _bus/ after the pattern's subscriber left"
        assert heard == ["_bus/qa/ping"], heard
        assert unsubs == [], unsubs
    finally:
        pub.stop()
        sub.stop()


def test_subscribing_and_unsubscribing_one_pattern_from_two_threads_never_sends_an_unsubscribe(broker):
    """A subscribe can lose its filter to a racing unsubscribe of the same pattern only if an
    UNSUBSCRIBE is in flight. None is ever sent, so the filter cannot be lost: 200 racing pairs, then a
    publish reaches the subscriber left."""
    import threading
    sub, t = _bus(broker.port, "pairs-sub")
    pub, put = _publisher(broker.port, "pairs-pub")
    subs, unsubs = _counting(t)
    got: list = []
    try:
        for _ in range(200):
            old, new = (lambda *a: None), (lambda *a: None)
            sub.subscribe_pattern("pairs/*", old)
            start = threading.Barrier(2)
            a = threading.Thread(target=lambda: (start.wait(), sub.unsubscribe_pattern("pairs/*", old)))
            c = threading.Thread(target=lambda: (start.wait(), sub.subscribe_pattern("pairs/*", new)))
            a.start()
            c.start()
            a.join(5)
            c.join(5)
            sub.unsubscribe_pattern("pairs/*", new)
        sub.subscribe_pattern("pairs/*", lambda ns, new, old=None: got.append(new))
        put("pairs/x", 5)
        assert _wait(lambda: got, 5), "the last subscriber got nothing"
        assert got == [5], got
        assert unsubs == [] and subs == ["composeio/+/pairs/#"], (subs, unsubs)
    finally:
        pub.stop()
        sub.stop()


def test_the_transport_keeps_a_pattern_filter_and_subscribes_it_once():
    """Broker-free: a second `subscribe_pattern` of a live filter sends no SUBSCRIBE, and the transport
    offers no `unsubscribe_pattern` (main's MQTTTransport had none)."""
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    t, client, _ = _connected(Properties(PacketTypes.CONNACK))       # fam/* subscribed once
    n = len(client.subs)
    t.subscribe_pattern("fam/*")
    assert len(client.subs) == n, "a second subscription of a live filter sent a SUBSCRIBE"
    assert not hasattr(t, "unsubscribe_pattern"), "the transport can narrow a pattern filter again"
    assert "composeio/+/fam/#" in t._pattern_topics
