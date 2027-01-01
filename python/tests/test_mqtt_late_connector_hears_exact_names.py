"""An exact subscriber made before its MQTT connector was attached hears that connector's traffic
([SPEC:CXC-INTENT-DELIVERY]).

The MQTT transport routes every copy by its subscription identifier to the subscriptions of the filter it was sent for
(`BusMessage.delivered_for`). A name the transport was never asked for has no filter, so no copy is ever for it: over
such a connector its exact subscriber is called by a pattern's copy at best, and on a command that keeps no value
(`declare_command(..., keeps_value=False)`) by no copy at all, nor are its receipt subscribers. So `attach_connector`
tells a new connector every exact name that has a subscriber, as it tells it every pattern
(test_mqtt_late_connector_hears_patterns.py).

Each case: bus b, with no connector, declares `verbs/x/request` a command and subscribes it exactly, for receipts and
with an on_message monitor (and, in two shapes, with an overlapping `verbs/*`); then its MQTT connector is attached.
Bus a sends three different values. b's exact and receipt subscribers are each called once per send, on a name that
keeps no value and on one that keeps its value. Runs against a REAL mosquitto on 127.0.0.1 on a free port (skipped,
saying so, without one); the copies b's transport handled are counted, so the premise (one copy per filter) is checked.
"""
from __future__ import annotations

import time

import pytest

from composebus.bus import ComposeIOBus

from .test_mqtt_overlap_delivers_once import _bus, _wait, broker  # noqa: F401  (a fixture)

CMD = "verbs/x/request"
SENDS = [{"r": 1}, {"r": 2}, {"r": 3}]
SHAPES = {   # shape -> (an overlapping pattern on b, the connector attached to a started bus)
    "pattern-attach-before-start": (True, False),
    "bare-attach-before-start": (False, False),
    "pattern-attach-to-started-bus": (True, True),
}
KEEPS = [False, None]
KEEPS_IDS = ["keeps_value=False", "keeps-its-value"]


def _late_receiver(port, keeps, shape, exact=True):
    """b, subscribed before its connector exists; then the connector attached (before or after b's start) and up.
    `exact=False`: b holds no change subscriber on CMD, only the receipt subscriber (and the rest)."""
    from composeio.transport_mqtt import MQTTTransport
    pattern, started = SHAPES[shape]
    b = ComposeIOBus(f"late-exact-{shape}-{keeps}")
    b.declare_command(CMD, keeps_value=keeps)
    got: dict[str, list] = {"receipts": [], "monitor": []}
    if exact:
        got["exact"] = []
        b.subscribe(CMD, lambda ns, new, old=None: got["exact"].append(new))
    b.subscribe_receipts(CMD, lambda m: got["receipts"].append(m.value))
    if pattern:
        got["pattern"] = []
        b.subscribe_pattern("verbs/*", lambda ns, new, old=None: got["pattern"].append(new))
    b.on_message(lambda m: got["monitor"].append(m.value) if m.namespace == CMD else None)
    t = MQTTTransport(broker="127.0.0.1", port=port, client_id=f"late-exact-{shape}-{keeps}-{port}")
    handled: list = []
    inner = t._on_message
    t._on_message = lambda c, u, m: (inner(c, u, m), handled.append(m.topic))
    if started:
        b.start(announce_time=False)
        b.attach_connector(t, "global")
        t.start()
    else:
        b.attach_connector(t, "global")
        b.start(announce_time=False)
    assert _wait(lambda: t.is_connected), "b never connected"
    routes, own = t._routes(), f"{t._topic_prefix}/+/_bus/#"
    assert _wait(lambda: own in routes.live and not routes.pending), \
        f"premise: b's filters were not acknowledged: live {routes.live}, pending {routes.pending}"
    return b, t, got, handled


def check_a_late_connector_calls_the_exact_subscriber_once_per_send(port, keeps, shape, exact=True) -> None:
    """a sends three different values on CMD. b's exact and receipt subscribers (and its pattern subscriber, where it
    has one) are called once per send, with the values sent, in order; so is its on_message monitor. Then the premise:
    b's transport holds a filter for the exact name, and handled one copy per filter per send."""
    a, _ = _bus(port, f"late-exact-a-{shape}-{keeps}")
    b = t = None
    try:
        a.declare_command(CMD, keeps_value=keeps)
        b, t, got, handled = _late_receiver(port, keeps, shape, exact)
        for value in SENDS:
            a.publish_state(CMD, value, source="agent")
        _wait(lambda: len(got["monitor"]) >= len(SENDS) and len(got["receipts"]) >= len(SENDS), 5)
        time.sleep(0.3)
        if exact:
            assert got["exact"] == SENDS, \
                f"late attach: the exact subscriber was called {len(got['exact'])} times: {got['exact']}"
        assert got["receipts"] == SENDS, \
            f"late attach: the receipt subscriber was called {len(got['receipts'])} times: {got['receipts']}"
        for key in ("pattern", "monitor"):
            if key in got:
                assert got[key] == SENDS, f"late attach: {key} {got[key]}"
        assert f"{t._topic_prefix}/+/{CMD}" in t._routes().live, \
            f"premise: b's transport holds no filter for {CMD}: {t._routes().live}"
        filters = 2 if SHAPES[shape][0] else 1
        on_cmd = [x for x in handled if x.endswith(CMD)]
        assert len(on_cmd) == filters * len(SENDS), \
            f"premise: b handled {len(on_cmd)} copies for {len(SENDS)} sends over {filters} filters"
        assert (b.get_state(CMD) is None) is (keeps is False), b.get_state(CMD)
    finally:
        for bus in (a, b):
            if bus is not None:
                bus.stop()
        if t is not None:
            t.stop()


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("keeps", KEEPS, ids=KEEPS_IDS)
def test_an_exact_subscriber_made_before_its_connector_is_called_once_per_send(broker, keeps, shape):
    """The real broker is asked for the exact name by the attach, so one copy per send is for it: the exact and receipt
    subscribers are called once per send, also beside an overlapping pattern."""
    check_a_late_connector_calls_the_exact_subscriber_once_per_send(broker.port, keeps, shape)


# What the old attach (patterns only) gives, in each case: the first check that goes red.
OLD_ATTACH_RED = {
    (False, "pattern-attach-before-start"): r"the exact subscriber was called 0 times",
    (False, "bare-attach-before-start"): r"the exact subscriber was called 0 times",
    (False, "pattern-attach-to-started-bus"): r"the exact subscriber was called 0 times",
    (None, "pattern-attach-before-start"): r"the receipt subscriber was called 0 times",
    (None, "bare-attach-before-start"): r"the exact subscriber was called 0 times",
    (None, "pattern-attach-to-started-bus"): r"the receipt subscriber was called 0 times",
}


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("keeps", KEEPS, ids=KEEPS_IDS)
def test_negative_control_the_old_attach_that_tells_patterns_only_is_red(broker, monkeypatch, keeps, shape):
    """A planted fault: the attach tells a new connector the patterns and no exact name, as before. The check must go
    red: no copy is for the exact name, so the exact subscriber of a name that keeps no value is called by none, nor the
    receipt subscriber on either; on a name that keeps its value the pattern's copy still calls the exact subscriber."""
    monkeypatch.setattr(ComposeIOBus, "_exact_names_subscribed", lambda self: [])
    with pytest.raises(AssertionError, match=OLD_ATTACH_RED[(keeps, shape)]):
        check_a_late_connector_calls_the_exact_subscriber_once_per_send(broker.port, keeps, shape)


@pytest.mark.parametrize("keeps", KEEPS, ids=KEEPS_IDS)
def test_a_receipt_subscriber_made_before_its_connector_hears_each_send_beside_a_pattern(broker, keeps):
    """`subscribe_receipts` alone on the name, beside an overlapping `verbs/*`, both before the attach: the case
    `subscribe_receipts` listed as known not to be heard (a pattern's copy is not for it). The attach asks the broker
    for the name, so its own copy calls the receipt subscriber once per send."""
    check_a_late_connector_calls_the_exact_subscriber_once_per_send(
        broker.port, keeps, "pattern-attach-before-start", exact=False)


@pytest.mark.parametrize("keeps", KEEPS, ids=KEEPS_IDS)
def test_negative_control_the_old_attach_leaves_a_receipt_subscriber_deaf(broker, monkeypatch, keeps):
    """The same planted fault as above, receipt subscriber alone: red, it hears no copy."""
    monkeypatch.setattr(ComposeIOBus, "_exact_names_subscribed", lambda self: [])
    with pytest.raises(AssertionError, match=r"the receipt subscriber was called 0 times"):
        check_a_late_connector_calls_the_exact_subscriber_once_per_send(
            broker.port, keeps, "pattern-attach-before-start", exact=False)
