"""On every connect the transport replays the last retained STATE it sent.

[SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-RETAINED-REASSERT-ON-RECONNECT], tested by
[CXC-SOB-TEST-RETAINED-REASSERT-ON-RECONNECT] (spec 46, acceptance row SOB-C14).

THE DEFECT. A broker that restarts uncleanly loses the retained state written after
its last autosave. A publish-on-change source does not re-send on reconnect, so the
value stays absent until it next changes. The fix lives in the transport: it caches
the exact payload of each retained STATE send and, on every CONNACK (re-subscribe,
then the pre-connect flush, then the replay), publishes it again byte for byte with
only the REMAINING expiry.

TWO LEGS. The fake leg uses a fake paho client against a fake broker that can be
taken down and brought back with its retained store cleared, on an injected clock
(the shape of `FakeBroker` in test_transport_mqtt_reconnect.py, extended with a
retained store). The real leg starts a throwaway `mosquitto` on a loopback port
chosen here, with persistence on, kills it with SIGKILL before its autosave, and
restarts it. It never touches any other broker. Skipped when no `mosquitto` is on
the path (stated loudly in the skip reason).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time

import pytest

paho = pytest.importorskip("paho.mqtt.client")

import composeio.transport_mqtt as tm                              # noqa: E402
from composeio.paho_compat import new_paho_client                # noqa: E402
from composeio.bus import ComposeIOBus                             # noqa: E402
from composeio.transport import BusMessage, MessageType            # noqa: E402
from composeio.transport_mqtt import MQTTTransport                 # noqa: E402

E = MQTTTransport.RETAIN_EXPIRY_DEFAULT_S          # the default horizon, 86400 s
TOPIC = "composeio/global/fleet/roster"


# --------------------------------------------------------------------------- #
# Instruments: an injected clock, a broker that can lose its retained store
# --------------------------------------------------------------------------- #
class Clock:
    def __init__(self):
        self.t = 5000.0

    def __call__(self):
        return self.t


class FakeBroker:
    def __init__(self, clock):
        self.clock = clock
        self.up = True
        self.store: dict[str, tuple[str, int, float]] = {}   # topic -> payload, expiry, at
        self.wire: list[dict] = []                            # every publish, in order

    def publish(self, topic, payload, qos, retain, expiry):
        self.wire.append({"topic": topic, "payload": payload, "qos": qos,
                          "retain": retain, "expiry": expiry,
                          "at": self.clock()})
        if retain:
            self.store[topic] = (payload, expiry, self.clock())

    def read(self, topic):
        got = self.store.get(topic)
        if got is None:
            return None
        payload, expiry, at = got
        remaining = expiry - int(self.clock() - at)
        return None if remaining <= 0 else (payload, remaining)

    def restart_losing_state(self):
        """An unclean restart: the retained store written since autosave is gone."""
        self.store.clear()

    def count(self, topic):
        return sum(1 for w in self.wire if w["topic"] == topic)


class FakePaho:
    broker: FakeBroker = None
    instances: list = []

    def __init__(self, client_id="", protocol=None, **kw):
        self.on_connect = self.on_connect_fail = None
        self.on_message = self.on_disconnect = None
        self.loop_running = self.wants_connection = self.tcp_up = False
        self.sessions: list[list[str]] = []
        self.fail_publish = False        # a send that RAISES, as paho does when it cannot queue
        FakePaho.instances.append(self)

    def username_pw_set(self, *a, **k):
        pass

    def will_set(self, *a, **k):
        pass

    def reconnect_delay_set(self, *a, **k):
        pass

    def connect_async(self, host, port=1883, keepalive=60, **kw):
        self.wants_connection = True

    def loop_start(self):
        self.loop_running = True

    def loop_stop(self):
        self.loop_running = False

    def disconnect(self):
        self.wants_connection = self.tcp_up = False

    def pump(self):
        if not (self.loop_running and self.wants_connection) or self.tcp_up:
            return
        if self.broker.up:
            self.tcp_up = True
            self.sessions.append([])
            self.on_connect(self, None, {}, 0, None)
        elif self.on_connect_fail is not None:
            self.on_connect_fail(self, None)

    def drop(self):
        self.tcp_up = False
        self.on_disconnect(self, None, 7, None)

    def subscribe(self, topic, qos=0, options=None, properties=None):
        self.sessions[-1].append(topic)

    def message_callback_add(self, sub, cb):
        pass

    def publish(self, topic, payload=None, qos=0, retain=False, properties=None):
        if self.fail_publish:
            raise RuntimeError("publish refused")
        if not self.tcp_up:
            return
        expiry = getattr(properties, "MessageExpiryInterval", None)
        self.broker.publish(topic, payload, qos, retain, expiry)


class _Msg:
    """What paho hands `_on_message`."""

    def __init__(self, topic, payload, retain=False, remaining=None):
        self.topic = topic
        self.payload = payload.encode() if isinstance(payload, str) else payload
        self.retain = retain
        self.properties = type("P", (), {"MessageExpiryInterval": remaining})()


class World:
    def __init__(self, monkeypatch, *, replay=True):
        self.clock = Clock()
        self.broker = FakeBroker(self.clock)
        FakePaho.instances = []
        FakePaho.broker = self.broker
        monkeypatch.setattr(paho, "Client", FakePaho)
        monkeypatch.setattr(tm, "_monotonic", self.clock)
        self.t = MQTTTransport(broker="broker.invalid", client_id="probe")
        self.t.start()

    @property
    def client(self):
        return FakePaho.instances[-1]

    def pump(self, n=2):
        for _ in range(n):
            self.client.pump()

    def connect(self):
        self.pump()
        assert self.t.is_connected

    def outage_and_restart(self, *, lose_state=True):
        """Broker goes away under an established connection and returns."""
        self.broker.up = False
        self.client.drop()
        self.clock.t += 1.0              # time passes during an outage
        if lose_state:
            self.broker.restart_losing_state()
        self.broker.up = True
        self.pump()
        assert self.t.is_connected


def _state(ns="fleet/roster", value=None, source="fleet-roster", ts=None):
    m = BusMessage(namespace=ns, value=value if value is not None else [{"id": "a"}],
                   type=MessageType.STATE, scope="global", source=source,
                   sequence=41)
    if ts is not None:
        m.timestamp = ts
    return m


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def _first_payload(w, topic=TOPIC):
    return [x for x in w.broker.wire if x["topic"] == topic][0]["payload"]


def _check_byte_equal(original, got):
    assert got == original, "replayed payload is not byte-identical to the original"


def _check_age_keeps_counting(w, elapsed):
    """The age a receiver computes on the replayed copy equals the time since the
    ORIGINAL send, not zero."""
    payload, remaining = w.broker.read(TOPIC)
    age = json.loads(payload)["exp"] - remaining
    assert age >= elapsed, f"age {age} reset below the elapsed {elapsed}"


def _check_single_send(w, topic, n=1):
    assert w.broker.count(topic) == n, \
        f"{topic} went on the wire {w.broker.count(topic)} times, expected {n}"


# --------------------------------------------------------------------------- #
# 0. The instrument can fail
# --------------------------------------------------------------------------- #
def test_without_the_replay_the_value_stays_absent_after_the_restart(world, monkeypatch):
    """Negative control: the SAME sequence against the pre-change connect path (the
    replay switched off). The topic must be ABSENT, proving the fake broker really
    forgot; otherwise the positive test below proves nothing."""
    monkeypatch.setattr(MQTTTransport, "_replay_retained", lambda self, started: 0)
    world.connect()
    world.t.send(_state())
    assert world.broker.read(TOPIC) is not None
    world.outage_and_restart()
    assert world.broker.read(TOPIC) is None


# --------------------------------------------------------------------------- #
# 1. The requirement
# --------------------------------------------------------------------------- #
def test_retained_value_is_back_after_a_broker_restart_that_lost_state_with_no_source_change(world):
    world.connect()
    world.t.send(_state())
    assert world.broker.read(TOPIC) is not None
    world.outage_and_restart()
    got = world.broker.read(TOPIC)
    assert got is not None, "the retained roster did not come back"
    assert [w for w in world.broker.wire if w["topic"] == TOPIC][-1]["retain"] is True


def test_replay_keeps_the_original_seq_ts_and_src_byte_for_byte(world):
    world.connect()
    world.t.send(_state(ts=1234.5))
    original = _first_payload(world)
    world.clock.t += 600
    world.outage_and_restart()
    got, _ = world.broker.read(TOPIC)
    _check_byte_equal(original, got)
    d = json.loads(got)
    assert (d["seq"], d["ts"], d["src"]) == (41, 1234.5, "fleet-roster")


def test_replay_carries_the_remaining_expiry_and_the_age_keeps_counting(world):
    world.connect()
    world.t.send(_state())
    world.clock.t += 7200
    world.outage_and_restart()
    replay = [w for w in world.broker.wire if w["topic"] == TOPIC][-1]
    assert replay["expiry"] == E - 7201      # 7200 s, plus the 1 s outage
    assert json.loads(replay["payload"])["exp"] == E          # the exp field is the original E
    _check_age_keeps_counting(world, 7201)


def test_a_nearly_expired_entry_is_not_replayed(world):
    world.connect()
    world.t.send(_state())
    world.clock.t += E - 1                   # plus the 1 s outage: elapsed E, remaining 0
    world.outage_and_restart()
    assert world.broker.read(TOPIC) is None
    _check_single_send(world, TOPIC, 1)       # nothing, not even an expiry-0 publish, went out
    # one second short of expiry is still replayed, with remaining 1
    w2_clock = world.clock
    world.t.send(_state(value=[{"id": "b"}]))
    w2_clock.t += E - 2                      # plus the 1 s outage: elapsed E - 1
    world.outage_and_restart()
    assert [w for w in world.broker.wire if w["topic"] == TOPIC][-1]["expiry"] == 1


def test_first_connect_flush_is_not_followed_by_a_second_send(world):
    world.t.send(_state())                   # held: not connected yet
    assert world.broker.count(TOPIC) == 0
    world.connect()
    _check_single_send(world, TOPIC, 1)
    # not vacuous: the flushed send IS cached (the cache is fed by `_send_now`, which
    # the flush also runs), and the connect's replay skipped it as already sent
    h = world.t.health()
    assert h["retained_cached"] == 1 and h["retained_replayed"] == 0


def test_a_held_message_and_a_cached_topic_each_go_out_once_in_one_connect(world):
    world.connect()
    world.t.send(_state("a/cached", [1]))
    world.t.send(_state("fleet/roster", [{"id": "old"}]))
    world.broker.up = False
    world.client.drop()
    world.t.send(_state("fleet/roster", [{"id": "new"}], ts=999.0))   # held through the outage
    world.broker.restart_losing_state()
    world.clock.t += 1.0
    world.broker.up = True
    before_a = world.broker.count("composeio/global/a/cached")
    before_r = world.broker.count(TOPIC)
    world.pump()
    # the cached-only topic is replayed once; the held one goes out once (the NEWER value)
    assert world.broker.count("composeio/global/a/cached") == before_a + 1
    _check_single_send(world, TOPIC, before_r + 1)
    payload, _ = world.broker.read(TOPIC)
    assert json.loads(payload)["val"] == [{"id": "new"}], "the replay overwrote the newer held value"
    assert json.loads(payload)["ts"] == 999.0


def test_a_value_received_from_the_broker_is_never_replayed(world):
    world.connect()
    other = json.dumps({"ns": "peer/x", "type": "state", "src": "other", "ts": 1.0,
                        "scope": "global", "seq": 3, "val": 9, "exp": E})
    world.t._on_message(world.client, None,
                        _Msg("composeio/global/peer/x", other, retain=True, remaining=E - 5))
    world.t.send(_state())                    # control: OUR value is replayed ...
    world.outage_and_restart()
    assert world.broker.read(TOPIC) is not None
    assert world.broker.count("composeio/global/peer/x") == 0   # ... the peer's is not


def test_a_later_live_write_by_another_publisher_drops_the_cache_entry(world):
    world.connect()
    world.t.send(_state())
    mine = _first_payload(world)
    # (a) our own echo, same identity, and a retained delivery: both KEEP the entry
    world.t._on_message(world.client, None, _Msg(TOPIC, mine, retain=False))
    world.t._on_message(world.client, None, _Msg(TOPIC, mine, retain=True, remaining=E))
    assert TOPIC in world.t._retained_cache
    other_retained = json.dumps({"ns": "fleet/roster", "type": "state", "src": "rival",
                                 "ts": 9.0, "scope": "global", "seq": 1, "val": [], "exp": E})
    world.t._on_message(world.client, None, _Msg(TOPIC, other_retained, retain=True, remaining=E))
    assert TOPIC in world.t._retained_cache, "a retained delivery must not invalidate"
    # (b) a LIVE write by another publisher means a newer value exists: drop the entry
    live_other = json.dumps({"ns": "fleet/roster", "type": "state", "src": "rival",
                             "ts": 2000.0, "scope": "global", "seq": 2, "val": [], "exp": E})
    world.t._on_message(world.client, None, _Msg(TOPIC, live_other, retain=False))
    assert TOPIC not in world.t._retained_cache
    world.outage_and_restart()
    assert world.broker.read(TOPIC) is None, "an older value overwrote a newer writer"


def test_the_replay_does_not_advance_the_bus_sequence(monkeypatch):
    """The replay is the TRANSPORT's: it draws nothing from the bus. composebus 0.1.6 numbers
    each (source, namespace) on its own counter, so one key's seq no longer shows a draw made
    for another key; the bus-wide publish ordinal ([REQ-SEQ-FIELD-AT-BRIDGE]) does, and it is the
    check here. Every publish on the bus, whatever its key, takes the next ordinal."""
    w = World(monkeypatch)
    bus = ComposeIOBus(bus_id="console", global_transport=w.t)
    w.connect()
    bus.publish_state("fleet/roster", [{"id": "a"}], source="fleet-roster")
    first = bus.message_log[-1].publish_ordinal
    assert first is not None
    w.outage_and_restart()
    assert w.broker.read(TOPIC) is not None
    assert bus._publish_ordinal == first, "the replay drew a publish ordinal from the bus"
    bus.publish_state("fleet/roster", [{"id": "b"}], source="fleet-roster")
    assert bus.message_log[-1].publish_ordinal == first + 1, "a replay drew from the bus"
    # the wire seq of the key still counts on (and is not the check any more)
    seqs = [json.loads(x["payload"])["seq"] for x in w.broker.wire if x["topic"] == TOPIC]
    assert seqs[-1] == seqs[0] + 1


def test_health_reports_cached_and_replayed_counts(world):
    h = world.t.health()
    assert h["retained_cached"] == 0 and h["retained_replayed"] == 0
    world.connect()
    world.t.send(_state("a/one", 1))
    world.t.send(_state("a/two", 2))
    assert world.t.health()["retained_cached"] == 2
    world.outage_and_restart()
    h = world.t.health()
    assert h["retained_replayed"] == 2 and h["retained_cached"] == 2


def test_the_connect_logs_what_it_replayed_and_skipped(world, caplog):
    world.connect()
    world.t.send(_state())
    with caplog.at_level("INFO", logger="composeio.transport.mqtt"):
        world.outage_and_restart()
    line = [r.getMessage() for r in caplog.records if "retained replay" in r.getMessage()]
    assert line and "1 topic(s) replayed" in line[-1] and "0 skipped" in line[-1]


def test_a_failed_publish_is_not_cached_and_so_never_replayed(world):
    """The entry is recorded only after publish returned without raising: a send
    that failed was never on the wire, so it is not a value to restore."""
    world.connect()
    # One attempt only: the failed message is dropped at once ([CXC-SOB-HQ-R4-TRANSIENT]),
    # so after the restart nothing is queued for the topic and only a wrong replay of
    # it could reach the broker.
    world.t.FLUSH_RETRY_MAX_ATTEMPTS = 1
    world.client.fail_publish = True
    world.t.send(_state())
    world.client.fail_publish = False
    assert world.t.health()["pending"] == 0
    assert world.t.health()["send_dropped_transient"] == 1
    assert TOPIC not in world.t._retained_cache
    world.outage_and_restart()
    assert TOPIC not in world.t._retained_cache
    assert world.broker.read(TOPIC) is None, "a send that failed was replayed"
    assert world.broker.count(TOPIC) == 0


def test_a_failed_publish_leaves_the_previous_good_value_cached(world):
    world.connect()
    world.t.send(_state(value=[{"id": "good"}]))
    good = _first_payload(world)
    world.client.fail_publish = True
    # A transient failure of the first attempt queues the newer message and does
    # not raise ([CXC-SOB-HQ-R4-TRANSIENT]); the cache keeps the previous good entry.
    world.t.send(_state(value=[{"id": "lost"}]))
    assert world.t.health()["pending"] == 1
    _check_byte_equal(good, world.t._retained_cache[TOPIC]["payload"])
    world.client.fail_publish = False
    world.outage_and_restart()
    # The replay skips a topic that still has a message in the queue
    # ([CXC-SOB-HQ-R1B-REPLAY]): the connect's flush publishes the newer value,
    # and the broker does not end on the older cached one.
    got, _ = world.broker.read(TOPIC)
    assert "lost" in got and "good" not in got
    world.t.stop()   # its held-queue retry may still wait for its interval, and the leak guard would see that thread


def test_only_state_is_cached(world):
    world.connect()
    for mtype in (MessageType.HEARTBEAT, MessageType.TIME_SYNC, MessageType.EVENT):
        world.t.send(BusMessage(namespace="n/" + mtype.value, value=1, type=mtype,
                                scope="global", source="s"))
    assert world.t._retained_cache == {}


def test_bus_client_health_keeps_the_same_keys_with_none(monkeypatch):
    from composeio import bus_client
    h = bus_client.health("mqtt://127.0.0.1:1")
    assert h["retained_cached"] is None and h["retained_replayed"] is None
    assert set(h) == set(MQTTTransport(broker="127.0.0.1").health())


@pytest.mark.parametrize("seed", [20261127, 7, 1234])
def test_replay_under_concurrent_senders_and_reconnects_loses_nothing_and_never_ends_stale(seed):
    """The flush stress of test_transport_mqtt_pending.py, with the replay ON. The
    replay deliberately duplicates the last value of a topic on each connect, so
    exactly-once no longer holds; what must hold is: nothing lost, each thread's
    values still in order once adjacent duplicates are folded, and the LAST
    publish on every topic is the last value sent (a replay that landed after a
    newer send, leaving the broker's retained copy stale, is the race this guards:
    publish and cache entry are recorded under one lock)."""
    import random
    import sys
    rng = random.Random(seed)
    n_threads, per_thread = 8, 300

    class Rec:
        def __init__(self):
            self.pub = []
            self.lock = threading.Lock()

        def publish(self, topic, payload, qos=0, retain=False, properties=None):
            with self.lock:
                self.pub.append((topic, payload))

        def subscribe(self, *a, **k):
            pass

        def message_callback_add(self, *a):
            pass

    t = MQTTTransport(broker="test.local", client_id="t")
    rec = Rec()
    t._client = rec
    t._connected = True
    t.PENDING_MAX = n_threads * per_thread * 2
    stop = threading.Event()
    go = threading.Barrier(n_threads + 1)

    def sender(k):
        go.wait()
        for i in range(per_thread):
            t.send(BusMessage(namespace=f"stress/t{k}", value=i, type=MessageType.STATE,
                              scope="global", source="s", sequence=i))
            if rng.random() < 0.05:
                time.sleep(0)

    def flapper():
        go.wait()
        while not stop.is_set():
            t._on_connect(rec, None, {}, 0)
            time.sleep(rng.random() * 0.0005)
            t._on_disconnect(rec, None, 1)
            time.sleep(rng.random() * 0.0005)

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        senders = [threading.Thread(target=sender, args=(k,)) for k in range(n_threads)]
        f = threading.Thread(target=flapper)
        for th in senders:
            th.start()
        f.start()
        for th in senders:
            th.join(60)
        stop.set()
        f.join(60)
    finally:
        sys.setswitchinterval(old)
    assert not f.is_alive() and not any(th.is_alive() for th in senders)
    t._on_connect(rec, None, {}, 0)
    assert t._pending == []
    per: dict[str, list] = {}
    for topic, payload in rec.pub:
        if topic.startswith("composeio/global/stress/"):
            per.setdefault(topic, []).append(json.loads(payload)["val"])
    for k in range(n_threads):
        got = per[f"composeio/global/stress/t{k}"]
        folded = [v for j, v in enumerate(got) if j == 0 or v != got[j - 1]]
        assert folded == list(range(per_thread)), f"thread {k}: lost or reordered"
        assert got[-1] == per_thread - 1, f"thread {k}: the last publish is stale ({got[-1]})"


# --------------------------------------------------------------------------- #
# 2. The planted faults: each must be CAUGHT by the assertion that guards it
# --------------------------------------------------------------------------- #
def test_planted_restamp_is_caught(world, monkeypatch):
    """A replay that rebuilds the message (new ts, new seq) must fail byte equality."""
    def restamp(self, started):
        for topic, e in list(self._retained_cache.items()):
            d = json.loads(e["payload"])
            d["seq"], d["ts"] = d["seq"] + 1000, d["ts"] + 1.0
            self._client.publish(topic, json.dumps(d), qos=e["qos"], retain=True,
                                 properties=tm._publish_properties(e["expiry"]))
        return 0
    monkeypatch.setattr(MQTTTransport, "_replay_retained", restamp)
    world.connect()
    world.t.send(_state(ts=1234.5))
    original = _first_payload(world)
    world.outage_and_restart()
    got, _ = world.broker.read(TOPIC)
    with pytest.raises(AssertionError, match="byte-identical"):
        _check_byte_equal(original, got)


def test_planted_fresh_expiry_is_caught(world, monkeypatch):
    """A replay with a full E resets the age to 0: the age assertion must fail."""
    def fresh(self, started):
        for topic, e in list(self._retained_cache.items()):
            self._client.publish(topic, e["payload"], qos=e["qos"], retain=True,
                                 properties=tm._publish_properties(e["expiry"]))
        return 0
    monkeypatch.setattr(MQTTTransport, "_replay_retained", fresh)
    world.connect()
    world.t.send(_state())
    world.clock.t += 7200
    world.outage_and_restart()
    with pytest.raises(AssertionError, match="age .* reset"):
        _check_age_keeps_counting(world, 7200)


def test_planted_replay_before_flush_is_caught(world, monkeypatch):
    """Replaying BEFORE the flush sends the held topic twice (old, then new): the
    single-send assertion must fail."""
    real_flush = MQTTTransport._flush_pending
    real_replay = MQTTTransport._replay_retained

    def replay_first(self):
        # replays everything, knows neither the flush nor the queue (the replay
        # skips a queued topic, [CXC-SOB-HQ-R1B-REPLAY], so the queue is hidden)
        with self._pending_lock:
            queued, self._pending = self._pending, []
            try:
                real_replay(self, float("inf"))
            finally:
                self._pending = queued
        return real_flush(self)
    monkeypatch.setattr(MQTTTransport, "_flush_pending", replay_first)
    world.connect()
    world.t.send(_state(value=[{"id": "old"}]))
    world.broker.up = False
    world.client.drop()
    world.t.send(_state(value=[{"id": "new"}]))
    world.clock.t += 1.0
    world.broker.up = True
    before = world.broker.count(TOPIC)
    world.pump()
    with pytest.raises(AssertionError, match="went on the wire"):
        _check_single_send(world, TOPIC, before + 1)


# --------------------------------------------------------------------------- #
# 3. The real leg: an unclean mosquitto kill, on a throwaway loopback broker
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Mosquitto:
    """A throwaway broker we start ourselves on 127.0.0.1:<port> with persistence."""

    def __init__(self, workdir, port):
        self.dir = workdir
        self.port = port
        self.conf = os.path.join(workdir, "mosquitto.conf")
        with open(self.conf, "w") as f:
            f.write(f"listener {port} 127.0.0.1\nallow_anonymous true\n"
                    f"persistence true\npersistence_location {workdir}/\n"
                    f"persistence_file mosq.db\nautosave_interval 3600\n"
                    f"autosave_on_changes false\n")
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            ["mosquitto", "-c", self.conf],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("throwaway mosquitto did not come up")

    def kill9(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=10)

    def terminate(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=10)


def _read_retained(port, topic, timeout=5.0):
    """A fresh MQTT 5 subscriber: (payload str, MessageExpiryInterval) or None."""
    got = {}
    done = threading.Event()
    c = new_paho_client(mqtt=paho, client_id="reader", protocol=paho.MQTTv5)

    def on_connect(c, u, f, rc, p=None):
        c.subscribe(topic, qos=1)

    def on_message(c, u, m):
        got["payload"] = m.payload.decode()
        got["expiry"] = getattr(m.properties, "MessageExpiryInterval", None)
        got["retain"] = m.retain
        done.set()
    c.on_connect, c.on_message = on_connect, on_message
    c.connect("127.0.0.1", port)
    c.loop_start()
    done.wait(timeout)
    c.loop_stop()
    c.disconnect()
    return got or None


def _real_leg(tmp_path, *, replay):
    if shutil.which("mosquitto") is None:
        pytest.skip("no `mosquitto` binary on PATH: the REAL-broker leg of SOB-C14 was NOT run")
    workdir = str(tmp_path)
    broker = Mosquitto(workdir, _free_port())
    broker.start()
    t = None
    try:
        t = MQTTTransport(broker="127.0.0.1", port=broker.port, client_id="real-leg")
        if not replay:
            t._replay_retained = lambda started: 0       # the pre-change connect path
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and not t.is_connected:
            time.sleep(0.05)
        assert t.is_connected, "transport never connected to the throwaway broker"
        t.send(_state(ts=1234.5))
        deadline = time.time() + 5
        while time.time() < deadline and _read_retained(broker.port, TOPIC, 1.0) is None:
            pass
        before = _read_retained(broker.port, TOPIC)
        assert before is not None, "retained value never reached the broker"
        original = t._retained_cache[TOPIC]["payload"]
        time.sleep(1.2)                                   # age the value past one whole second
        broker.kill9()                                    # SIGKILL: before the autosave
        broker.start()                                    # the state is gone
        if not replay:
            # With the replay off nothing can re-send it, so a cold broker reads empty.
            # (With it on, a reader here can race the replay's LIVE delivery.)
            assert _read_retained(broker.port, TOPIC, 1.0) is None, \
                "the restarted broker still had the value: the kill was not unclean"
        if replay:
            deadline = time.time() + 45
            while time.time() < deadline and t._retained_replayed < 1:
                time.sleep(0.1)
        else:
            deadline = time.time() + 12                   # let it reconnect
            while time.time() < deadline and not t.is_connected:
                time.sleep(0.1)
            time.sleep(1.0)
        return original, _read_retained(broker.port, TOPIC)
    finally:
        if t is not None:
            t.stop()
        broker.terminate()


def test_without_the_replay_a_real_unclean_kill_leaves_the_value_absent(tmp_path):
    """Negative control for the real leg: replay off, SIGKILL, restart -> absent."""
    original, after = _real_leg(tmp_path, replay=False)
    assert after is None


def test_retained_value_survives_an_unclean_mosquitto_kill(tmp_path):
    original, after = _real_leg(tmp_path, replay=True)
    assert after is not None, "the retained value did not come back after the SIGKILL"
    assert after["payload"] == original, "payload not byte-identical to the original"
    assert 1 <= after["expiry"] <= E - 1, f"expiry {after['expiry']} not within [1, E-1]"
    assert bool(after["retain"]) is True, "the fresh subscriber was not handed a RETAINED copy"
