"""Overlapping MQTT subscriptions: every copy goes to the subscribers of the filter it was sent for,
once ([SPEC:CXC-INTENT-DELIVERY]; `MQTT5_ADOPTION["subscription_identifiers"]`).

A bus that holds `subscribe_receipts("fam/x")`, `subscribe_pattern("fam/*")` and `subscribe_pattern("*")`
asks the broker for three filters that all match `fam/x`. MQTT 5 §3.3.4 lets the broker send one copy
per matching subscription, each with that subscription's identifier (mosquitto 2.1.2 does), and it sends
a retained value again only for the subscription just made. So the transport gives every filter its
own identifier and hands a copy to the subscribers of exactly the filters it names. The bus's consumers
of no one subscription (freshness, events, on_message monitors) take the copy of the oldest live filter.
Equal bytes never suppress a publish.

The broker tests use a REAL mosquitto on 127.0.0.1 (a free port, stopped by pid; persistence in the
test's own folder where a restart is tested) and count the copies paho hands the transport, so each
premise (how many copies the broker really sent) is checked, not assumed. Without `mosquitto` on the
PATH they skip, saying so. The broker-free tests pin the routing rule itself.
"""
from __future__ import annotations

import json
import logging
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace

import pytest

from composebus.bus import ComposeIOBus
from composebus.namespace import Namespace, Scope
from composebus.peer.critical import CriticalAckOrigin
from composebus.transport_local import LocalTransport

N_PACED = 1000


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _wait(pred, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _port_open(port) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        return True
    except OSError:
        return False


class _Broker:
    """A loopback mosquitto; `persist` keeps retained values across `restart()`."""

    def __init__(self, folder, persist=False):
        self.port = _free_port()
        extra = (f"persistence true\npersistence_location {folder}/\n"
                 f"persistence_file m{self.port}.db\n") if persist else ""
        self.conf = folder / f"m{self.port}.conf"
        self.conf.write_text(f"listener {self.port} 127.0.0.1\nallow_anonymous true\n{extra}")
        self.proc = None
        self.start()

    def start(self):
        self.proc = subprocess.Popen([shutil.which("mosquitto"), "-c", str(self.conf)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert _wait(lambda: _port_open(self.port)), "mosquitto did not come up"

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(10)
            self.proc = None


@pytest.fixture
def broker(tmp_path):
    if shutil.which("mosquitto") is None:
        pytest.skip("no `mosquitto` on PATH: the REAL-broker test was NOT run")
    pytest.importorskip("paho.mqtt.client")
    b = _Broker(tmp_path)
    try:
        yield b
    finally:
        b.stop()


@pytest.fixture
def persistent_broker(tmp_path):
    if shutil.which("mosquitto") is None:
        pytest.skip("no `mosquitto` on PATH: the REAL-broker test was NOT run")
    pytest.importorskip("paho.mqtt.client")
    b = _Broker(tmp_path, persist=True)
    try:
        yield b
    finally:
        b.stop()


def _bus(port, name, copies=None):
    """A started bus on the loopback broker; `copies` collects every topic paho hands its transport."""
    from composeio.transport_mqtt import MQTTTransport
    t = MQTTTransport(broker="127.0.0.1", port=port, client_id=f"{name}-{port}")
    if copies is not None:
        inner = t._on_message
        t._on_message = lambda c, u, m: (copies.append(m.topic), inner(c, u, m))
    bus = ComposeIOBus(name, global_transport=t)
    bus.start(announce_time=False)
    assert _wait(lambda: t.is_connected), f"{name} never connected"
    return bus, t


def _retain(port, values):
    """Leave retained values on the broker from a bus that is then stopped (so no later replay)."""
    pub, _ = _bus(port, "retainer")
    for name, value in values:
        pub.register_namespace(name, "json", scope=Scope.GLOBAL)
        pub.publish_state(name, value, source="agent")
    time.sleep(0.4)
    pub.stop()


class _Watch:
    """Every way a bus hands an arrived value to a consumer, recorded per consumer."""

    def __init__(self, bus, receipts=None, patterns=(), monitor=True):
        self.got: dict[str, list] = {}
        if receipts:
            self.got["receipts"] = []
            bus.subscribe_receipts(receipts, lambda m: self.got["receipts"].append(m.value))
        for p in patterns:
            self.got[p] = []
            bus.subscribe_pattern(p, lambda ns, new, old=None, p=p: self.got[p].append((ns, new)))
        if monitor:
            self.got["monitor"] = []
            bus.on_message(lambda m: self.got["monitor"].append((m.namespace, m.value))
                           if not m.namespace.startswith("_") else None)

    def of(self, key, prefix=""):
        return sorted((x for x in self.got[key]
                       if not isinstance(x, tuple) or x[0].startswith(prefix)), key=repr)

    def clear(self):
        for v in self.got.values():
            v.clear()


# --------------------------------------------------------------------------- #
# Acceptance 1: paced publishes over overlapping exact, pattern and '*' subscriptions
# --------------------------------------------------------------------------- #
def test_paced_publishes_over_overlapping_subscriptions_reach_each_subscriber_once(broker):
    copies: list = []
    sub, _ = _bus(broker.port, "burst-sub", copies)
    w = _Watch(sub, receipts="burst/x", patterns=("burst/*", "*"))
    changes: list = []
    sub.subscribe("burst/x", lambda ns, new, old=None: changes.append(new))
    pub, _ = _bus(broker.port, "burst-pub")
    try:
        pub.register_namespace("burst/x", "json", scope=Scope.GLOBAL)
        time.sleep(0.5)
        for i in range(N_PACED):
            pub.publish_state("burst/x", i, source="agent")
            time.sleep(0.004)
        assert _wait(lambda: len(w.got["receipts"]) >= N_PACED and len(w.got["*"]) >= N_PACED, 30)
        time.sleep(1.0)
        on_x = [c for c in copies if c.endswith("/burst/x")]
        assert len(on_x) == 3 * N_PACED, \
            f"premise: the broker sent {len(on_x)} copies for {N_PACED} publishes, not 3 each"
        counts = {"receipts": len(w.got["receipts"]), "burst/*": len(w.got["burst/*"]),
                  "*": len(w.of("*", "burst/")), "monitor": len(w.of("monitor", "burst/")),
                  "subscribe": len(changes)}
        assert counts == dict.fromkeys(counts, N_PACED), counts
        assert w.got["receipts"] == list(range(N_PACED))
    finally:
        pub.stop()
        sub.stop()


# --------------------------------------------------------------------------- #
# Acceptance 2: a later subscriber, and every subscriber after a broker restart
# --------------------------------------------------------------------------- #
X, Y = ("fam/x", 1), ("fam/y", 2)


def test_a_later_pattern_or_star_subscriber_gets_every_retained_value(broker):
    """An exact subscriber first, then `fam/*`, then `*`; and a second bus
    with `fam/*` first, then `*`. Each later subscriber gets x and y once; nobody earlier gets them again."""
    _retain(broker.port, (X, Y))
    a, _ = _bus(broker.port, "late-a")
    c, _ = _bus(broker.port, "late-c")
    try:
        wa = _Watch(a, receipts="fam/x")
        assert _wait(lambda: wa.got["receipts"] == [1], 5), wa.got
        a.subscribe_pattern("fam/*", lambda ns, new, old=None: wa.got.setdefault("fam/*", []).append((ns, new)))
        assert _wait(lambda: len(wa.got.get("fam/*", [])) >= 2, 5), f"A: fam/* got {wa.got.get('fam/*')}"
        a.subscribe_pattern("*", lambda ns, new, old=None: wa.got.setdefault("*", []).append((ns, new)))
        assert _wait(lambda: len(wa.of("*", "fam/") if "*" in wa.got else []) >= 2, 5), \
            f"B: '*' got {wa.got.get('*')}"
        time.sleep(0.6)
        assert wa.of("fam/*") == [X, Y], f"A: the later fam/* subscriber got {wa.of('fam/*')}"
        assert wa.of("*", "fam/") == [X, Y], f"B: the later '*' subscriber got {wa.of('*', 'fam/')}"
        assert wa.got["receipts"] == [1], f"the earlier receipts subscriber got {wa.got['receipts']}"
        assert wa.of("monitor", "fam/") == [X, Y], f"the bus's monitor got {wa.of('monitor', 'fam/')}"

        wc = _Watch(c, patterns=("fam/*",))
        assert _wait(lambda: len(wc.got["fam/*"]) >= 2, 5), wc.got
        c.subscribe_pattern("*", lambda ns, new, old=None: wc.got.setdefault("*", []).append((ns, new)))
        assert _wait(lambda: len(wc.of("*", "fam/") if "*" in wc.got else []) >= 2, 5), \
            f"C: '*' got {wc.got.get('*')}"
        time.sleep(0.6)
        assert wc.of("*", "fam/") == [X, Y], f"C: the later '*' subscriber got {wc.of('*', 'fam/')}"
        assert wc.of("fam/*") == [X, Y], f"C: the earlier fam/* subscriber got {wc.of('fam/*')}"
    finally:
        a.stop()
        c.stop()


def test_after_a_broker_restart_every_subscriber_gets_the_retained_values_once(persistent_broker):
    """For every subscriber: the broker keeps x and y over a restart, the bus reconnects
    with a clean session, and each subscriber is handed the current values once more, once."""
    br = persistent_broker
    _retain(br.port, (X, Y))
    sub, st = _bus(br.port, "restart-sub")
    w = _Watch(sub, receipts="fam/x", patterns=("fam/*", "*"))
    try:
        assert _wait(lambda: len(w.of("*", "fam/")) >= 2 and w.got["receipts"], 5), w.got
        time.sleep(0.5)
        w.clear()
        br.stop()
        assert _wait(lambda: not st.is_connected, 10)
        br.start()
        assert _wait(lambda: st.is_connected, 40), "the bus did not reconnect"
        assert _wait(lambda: len(w.of("*", "fam/")) >= 2 and len(w.got["fam/*"]) >= 2
                     and w.got["receipts"], 10), w.got
        time.sleep(1.0)
        assert w.got["receipts"] == [1], f"receipts after the restart: {w.got['receipts']}"
        assert w.of("fam/*") == [X, Y], f"fam/* after the restart: {w.of('fam/*')}"
        assert w.of("*", "fam/") == [X, Y], f"'*' after the restart: {w.of('*', 'fam/')}"
        assert w.of("monitor", "fam/") == [X, Y], f"monitor after the restart: {w.of('monitor', 'fam/')}"
    finally:
        sub.stop()


# --------------------------------------------------------------------------- #
# Acceptance 3: byte-identical publishes are three publishes
# --------------------------------------------------------------------------- #
def test_three_byte_identical_publishes_give_three_receipts(broker):
    """A publisher with no `ts` whose `seq` restarts at each boot (cyd/src/bus_mqtt.cpp) sends the
    same bytes after each reboot; each is a new instruction. A pattern over the name is held too, so
    the overlap is in play: three receipts and three pattern calls, not one and not six."""
    import paho.mqtt.client as mqtt

    from composeio.paho_compat import new_paho_client
    sub, _ = _bus(broker.port, "cyd-sub")
    w = _Watch(sub, receipts="cyd/button", patterns=("cyd/*",))
    raw = '{"ns":"cyd/button","type":"state","val":"open","src":"cyd-1","scope":"global","seq":1}'
    try:
        time.sleep(0.5)
        for boot in (1, 2, 3):
            # MQTT 3.1.1, as the CYD's esp-mqtt is built; paho's loop is run by hand, no thread.
            c = new_paho_client(mqtt=mqtt, client_id=f"cyd-boot{boot}-{broker.port}",
                                protocol=mqtt.MQTTv311)
            c.connect("127.0.0.1", broker.port)
            sent = c.publish("composeio/global/cyd/button", raw, qos=1, retain=True)
            end = time.monotonic() + 3
            while not sent.is_published() and time.monotonic() < end:
                c.loop(0.05)
            assert sent.is_published(), f"boot {boot}: the publish was not acknowledged"
            c.disconnect()
            time.sleep(0.3)
        assert _wait(lambda: len(w.got["receipts"]) >= 3, 5), w.got
        time.sleep(0.6)
        assert w.got["receipts"] == ["open"] * 3, w.got["receipts"]
        assert w.of("cyd/*") == [("cyd/button", "open")] * 3, w.of("cyd/*")
    finally:
        sub.stop()


# --------------------------------------------------------------------------- #
# Acceptance 4: unsubscribing one of two overlapping filters
# --------------------------------------------------------------------------- #
def test_unsubscribing_one_of_two_overlapping_patterns_stops_only_its_subscribers(broker):
    """`fam/*` (the oldest filter, so the bus's own copy comes through it), then receipts on `fam/x` and
    `*`. The last `fam/*` subscriber leaves: its filter stays at the broker (as on main, nothing is
    unsubscribed), its callback gets nothing more, and every other subscriber, the monitor too, still
    gets each publish once."""
    copies: list = []
    sub, _ = _bus(broker.port, "unsub-sub", copies)
    gone: list = []
    leaving = lambda ns, new, old=None: gone.append((ns, new))
    sub.subscribe_pattern("fam/*", leaving)
    w = _Watch(sub, receipts="fam/x", patterns=("*",))
    pub, _ = _bus(broker.port, "unsub-pub")
    try:
        for name in ("fam/x", "fam/y"):
            pub.register_namespace(name, "json", scope=Scope.GLOBAL)
        time.sleep(0.5)
        sub.unsubscribe_pattern("fam/*", leaving)
        time.sleep(0.4)
        copies.clear()
        for v in (10, 11, 12):
            pub.publish_state("fam/x", v, source="agent")
            time.sleep(0.05)
        pub.publish_state("fam/y", 20, source="agent")
        assert _wait(lambda: len(w.got["receipts"]) >= 3 and len(w.of("*", "fam/")) >= 4, 5), w.got
        time.sleep(0.6)
        assert len([c for c in copies if c.endswith("/fam/x")]) == 9, \
            f"premise: after the unsubscribe the broker sent {copies}, not three copies of each fam/x"
        assert gone == [], f"the unsubscribed pattern still got {gone}"
        assert w.got["receipts"] == [10, 11, 12], w.got["receipts"]
        assert w.of("*", "fam/") == sorted([("fam/x", 10), ("fam/x", 11), ("fam/x", 12), ("fam/y", 20)],
                                           key=repr), w.of("*", "fam/")
        assert w.of("monitor", "fam/") == w.of("*", "fam/"), w.of("monitor", "fam/")
    finally:
        pub.stop()
        sub.stop()


# --------------------------------------------------------------------------- #
# A command that keeps no value: one send, one call of its exact subscriber
# --------------------------------------------------------------------------- #
CMD = "verbs/x/request"


def check_one_send_calls_the_exact_subscriber_once(a, b, keeps, settle) -> None:
    """a and b declare CMD a command (`keeps_value=keeps`); b holds an exact and a `verbs/*`
    subscription on it, and an on_message monitor. a sends one `publish_state`, then one critical
    write and its three retries (all three due at one `pump`, the fault never). `settle(n)`
    returns once the copies of n sends have reached b.

    On a name that keeps no value the reset makes every copy look new, so the exact subscriber
    is called once per send or retry, and a pattern overlapping the name adds no call. On a name
    that keeps its value it is called on a change only. The pattern and on_message subscribers
    are called once per send or retry either way."""
    for bus in (a, b):
        bus.declare_command(CMD, keeps_value=keeps)
    exact, pattern, heard = [], [], []
    b.subscribe(CMD, lambda ns, new, old=None: exact.append(new))
    b.subscribe_pattern("verbs/*", lambda ns, new, old=None: pattern.append(new))
    b.on_message(lambda m: heard.append(m.value) if m.namespace == CMD else None)
    settle(0)
    a.publish_state(CMD, {"r": 1}, source="agent")
    settle(1)
    assert exact == [{"r": 1}], \
        f"one publish_state: the exact subscriber was called {len(exact)} times: {exact}"
    assert pattern == heard == [{"r": 1}], f"one publish_state: pattern {pattern}, on_message {heard}"
    for got in (exact, pattern, heard):
        got.clear()
    origin = CriticalAckOrigin(a, backoff_ms=(50, 200, 1000), fault_grace_ms=10**9, auto_retry=False)
    try:
        origin.publish_critical(CMD, {"r": 2}, ack_from=["nobody"], source="o")
        origin.pump(now=time.monotonic() + 10)
        settle(4)
    finally:
        origin.close()
    want = [{"r": 2}] * 4 if keeps is False else [{"r": 2}]
    assert exact == want, (f"a critical write and 3 retries: the exact subscriber was called "
                           f"{len(exact)} times: {exact}")
    assert pattern == heard == [{"r": 2}] * 4, \
        f"a critical write and 3 retries: pattern {pattern}, on_message {heard}"
    assert (b.get_state(CMD) is None) is (keeps is False), b.get_state(CMD)


def _mqtt_pair(port, keeps):
    """Two started buses on the broker, and `settle` for the check: b's two filters acknowledged
    first, then each wait until b's transport has handled two copies per send (one per filter),
    the premise the check rests on, counted and asserted."""
    from composeio.transport_mqtt import MQTTTransport
    a, _ = _bus(port, f"once-a-{keeps}")
    t = MQTTTransport(broker="127.0.0.1", port=port, client_id=f"once-b-{keeps}-{port}")
    handled: list = []
    inner = t._on_message
    t._on_message = lambda c, u, m: (inner(c, u, m), handled.append(m.topic))
    b = ComposeIOBus(f"once-b-{keeps}", global_transport=t)
    b.start(announce_time=False)
    assert _wait(lambda: t.is_connected), "b never connected"
    filters = {f"{t._topic_prefix}/+/{CMD}", t._pattern_topic("verbs/*")}

    def settle(sends):
        if sends == 0:
            routes = t._routes()
            assert _wait(lambda: filters <= routes.live and not routes.pending), \
                f"b's filters were not acknowledged: live {routes.live}, pending {routes.pending}"
            return
        want = 2 * sends
        assert _wait(lambda: len([x for x in handled if x.endswith(CMD)]) >= want), \
            f"premise: b handled {len(handled)} copies, fewer than two for each of {sends} sends"
        time.sleep(0.3)
        on_cmd = [x for x in handled if x.endswith(CMD)]
        assert len(on_cmd) == want, \
            f"premise: b handled {len(on_cmd)} copies for {sends} sends, not two each"
        handled.clear()
    return a, b, settle


@pytest.mark.parametrize("keeps", [False, None], ids=["keeps_value=False", "keeps-its-value"])
def test_one_send_calls_the_exact_subscriber_of_a_command_once_over_overlapping_filters(broker, keeps):
    """The real broker sends b one copy per filter, so each send arrives twice, once for the
    exact name and once for `verbs/*` (the premise, counted). Only the copy for the exact name
    calls the exact subscriber of a name that keeps no value."""
    a, b, settle = _mqtt_pair(broker.port, keeps)
    try:
        check_one_send_calls_the_exact_subscriber_once(a, b, keeps, settle)
    finally:
        a.stop()
        b.stop()


def test_negative_control_every_copy_calling_the_exact_subscriber_is_red(broker, monkeypatch):
    """A planted fault: the copy for the pattern calls the exact subscribers too, as every copy
    did before (`publish_state` from every copy). The check must go red at the first send."""
    monkeypatch.setattr(Namespace, "_set_calling_no_subscriber",
                        lambda self, value: self.publish_state(value))
    a, b, settle = _mqtt_pair(broker.port, False)
    try:
        with pytest.raises(AssertionError,
                           match=r"one publish_state: the exact subscriber was called 2 times"):
            check_one_send_calls_the_exact_subscriber_once(a, b, False, settle)
    finally:
        a.stop()
        b.stop()


@pytest.mark.parametrize("keeps", [False, None], ids=["keeps_value=False", "keeps-its-value"])
def test_one_send_calls_the_exact_subscriber_of_a_command_once_over_a_local_transport(keeps):
    """The twin, with no broker: two buses on one LocalTransport, which hands over one copy per
    send, unmarked, synchronously. The same check and the same counts as over MQTT."""
    wire = LocalTransport()
    a = ComposeIOBus(bus_id="a", local_transport=wire)
    b = ComposeIOBus(bus_id="b", local_transport=wire)
    a.start(announce_time=False)
    b.start(announce_time=False)
    try:
        check_one_send_calls_the_exact_subscriber_once(a, b, keeps, lambda sends: None)
    finally:
        a.stop()
        b.stop()


# --------------------------------------------------------------------------- #
# The fallback: a broker whose CONNACK offers no subscription identifiers
# --------------------------------------------------------------------------- #
def _no_ids_connack():
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    props = Properties(PacketTypes.CONNACK)
    props.SubscriptionIdentifierAvailable = 0
    return props


def test_without_subscription_identifiers_one_warning_and_every_copy_as_before(persistent_broker,
                                                                                caplog):
    """mosquitto cannot be configured without identifiers, so the CONNACK is simulated: the real
    broker's CONNACK is read as saying Subscription Identifiers Available = 0. The transport then
    subscribes without identifiers (the copies carry none), says so in ONE warning (not again at a
    reconnect), and delivers every copy as it did before identifiers: one publish over two
    overlapping filters is two receipts. A later pattern subscriber still gets the retained values."""
    from composeio.transport_mqtt import MQTTTransport
    br = persistent_broker
    _retain(br.port, (X,))
    t = MQTTTransport(broker="127.0.0.1", port=br.port, client_id=f"noids-{br.port}")
    seen_ids: list = []
    inner_connect, inner_message = t._on_connect, t._on_message
    t._on_connect = lambda c, u, f, rc, p=None: inner_connect(c, u, f, rc, _no_ids_connack())
    t._on_message = lambda c, u, m: (seen_ids.append(getattr(m.properties, "SubscriptionIdentifier", None)),
                                     inner_message(c, u, m))
    sub = ComposeIOBus("noids", global_transport=t)
    pub = None
    with caplog.at_level(logging.WARNING, logger="composeio.transport.mqtt"):
        sub.start(announce_time=False)
        try:
            assert _wait(lambda: t.is_connected)
            w = _Watch(sub, receipts="fam/x", patterns=())
            assert _wait(lambda: w.got["receipts"] == [1], 5), w.got
            later: list = []
            sub.subscribe_pattern("fam/*", lambda ns, new, old=None: later.append((ns, new)))
            assert _wait(lambda: X in later, 5), f"the later pattern subscriber got {later}"
            pub, _ = _bus(br.port, "noids-pub")
            pub.register_namespace("fam/x", "json", scope=Scope.GLOBAL)
            time.sleep(0.3)
            w.clear()
            pub.publish_state("fam/x", 5, source="agent")
            assert _wait(lambda: len(w.got["receipts"]) >= 2, 5), w.got
            time.sleep(0.4)
            assert w.got["receipts"] == [5, 5], \
                f"without identifiers one publish over two filters gave {w.got['receipts']}"
            br.stop()
            assert _wait(lambda: not t.is_connected, 10)
            br.start()
            assert _wait(lambda: t.is_connected, 40)
            time.sleep(0.5)
        finally:
            if pub is not None:
                pub.stop()
            sub.stop()
    assert seen_ids and all(i is None for i in seen_ids), f"copies carried identifiers: {seen_ids}"
    said = [r for r in caplog.records if "subscription identifiers" in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in said]
    assert "once per matching subscription" in said[0].getMessage()


# --------------------------------------------------------------------------- #
# The routing rule, without a broker
# --------------------------------------------------------------------------- #
class _Client:
    """A paho stand-in that records SUBSCRIBE packets and answers (rc, mid)."""

    def __init__(self):
        self.subs: list = []

    def subscribe(self, topic, qos=0, options=None, properties=None):
        self.subs.append((topic, getattr(properties, "SubscriptionIdentifier", None)))
        return 0, len(self.subs)

    def unsubscribe(self, topic):
        self.subs.append(("-" + topic, None))

    def message_callback_add(self, *a):
        pass


def _connected(connack):
    """A transport that subscribed a receipts-style exact name, then `fam/*`, then `*`, and connected."""
    from composeio.transport_mqtt import MQTTTransport
    t = MQTTTransport(broker="127.0.0.1", port=1, client_id="rule")
    got: list = []
    t.subscribe_all(lambda m: got.append((m.namespace, m.delivered_for, m.for_bus)))
    t.subscribe("fam/x", lambda m: None)
    t.subscribe_pattern("fam/*")
    t.subscribe_pattern("*")
    client = _Client()
    t._client = client
    t._on_connect(client, None, {}, 0, connack)
    return t, client, got


def _copy(topic, ids, value=1):
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    props = Properties(PacketTypes.PUBLISH)
    if ids:
        props.SubscriptionIdentifier = list(ids)
    payload = {"ns": topic.split("/", 2)[2], "type": "state", "src": "a", "ts": 1.5,
               "scope": "global", "seq": 7, "val": value}
    return SimpleNamespace(topic=topic, payload=json.dumps(payload).encode(), retain=False,
                           properties=props)


def _ids(client):
    return {topic: sid for topic, sid in client.subs}


def test_each_filter_is_subscribed_once_with_its_own_identifier_oldest_first():
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    t, client, _ = _connected(Properties(PacketTypes.CONNACK))
    assert [topic for topic, _ in client.subs] == [
        "composeio/+/fam/x", "composeio/+/fam/#", "composeio/#", "composeio/+/_bus/#"]
    assert [sid for _, sid in client.subs] == [[1], [2], [3], [4]]
    t.subscribe("fam/x", lambda m: None)              # a second subscriber of the same filter
    assert len(client.subs) == 4, "a filter already subscribed was subscribed again"
    t._on_connect(client, None, {}, 0, Properties(PacketTypes.CONNACK))   # a reconnect
    assert [sid for _, sid in client.subs[4:]] == [[1], [2], [3], [4]], "identifiers moved"


def test_a_copy_goes_to_the_filters_it_names_and_the_bus_takes_the_oldest_filters_copy():
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    t, client, got = _connected(Properties(PacketTypes.CONNACK))
    ids = _ids(client)
    exact, fam, star = (ids["composeio/+/fam/x"][0], ids["composeio/+/fam/#"][0],
                        ids["composeio/#"][0])
    for sid in (exact, fam, star):                         # one copy per filter (mosquitto)
        t._on_message(None, None, _copy("composeio/global/fam/x", [sid]))
    t._on_message(None, None, _copy("composeio/global/fam/x", [exact, fam, star]))   # one copy, all
    t._on_message(None, None, _copy("composeio/global/fam/y", [star]))   # retained for a new '*'
    t._on_message(None, None, _copy("composeio/global/fam/y", [fam]))    # its oldest filter
    assert got == [("fam/x", frozenset({"fam/x"}), True),
                   ("fam/x", frozenset({"fam/*"}), False),
                   ("fam/x", frozenset({"*"}), False),
                   ("fam/x", frozenset({"fam/x", "fam/*", "*"}), True),
                   ("fam/y", frozenset({"*"}), False),
                   ("fam/y", frozenset({"fam/*"}), True)], got


def test_a_copy_for_a_filter_of_no_subscription_that_is_not_the_bus_copy_goes_nowhere():
    """`composeio/+/_bus/#`, the transport's own filter, serves no bus subscription; `*` (older) owns
    `_bus/` topics. Its copy of a `_bus/` publish goes nowhere and is counted; the `*` copy is
    delivered, as the bus's own."""
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    t, client, got = _connected(Properties(PacketTypes.CONNACK))
    ids = _ids(client)
    infra, star = ids["composeio/+/_bus/#"][0], ids["composeio/#"][0]
    t._on_message(None, None, _copy("composeio/global/_bus/ping", [infra]))
    t._on_message(None, None, _copy("composeio/global/_bus/ping", [star]))
    assert got == [("_bus/ping", frozenset({"*"}), True)], got
    assert t.copies_for_no_subscriber == 1


def test_a_refused_filter_never_owns_the_bus_copy():
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties
    from paho.mqtt.reasoncodes import ReasonCodes
    t, client, got = _connected(Properties(PacketTypes.CONNACK))
    mid_exact = [topic for topic, _ in client.subs].index("composeio/+/fam/x") + 1
    t._on_subscribe(client, None, mid_exact, [ReasonCodes(PacketTypes.SUBACK, "Not authorized")])
    fam = _ids(client)["composeio/+/fam/#"][0]
    t._on_message(None, None, _copy("composeio/global/fam/x", [fam]))
    assert got == [("fam/x", frozenset({"fam/*"}), True)], got


def test_a_copy_without_identifiers_goes_to_everyone_as_it_comes():
    """The fallback's rule (and every test double's): no identifier, no routing, no suppression."""
    t, client, got = _connected(_no_ids_connack())
    assert [sid for _, sid in client.subs] == [None] * 4, "subscribed with identifiers anyway"
    for _ in range(2):
        t._on_message(None, None, _copy("composeio/global/fam/x", []))
    assert got == [("fam/x", None, True)] * 2, got
