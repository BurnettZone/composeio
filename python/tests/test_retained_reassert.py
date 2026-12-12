"""A change-only retained STATE source keeps its broker copy alive: re-send within H/3.

[SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-RETAINED-REASSERT-WITHIN-HORIZON], tested by
[CXC-SOB-TEST-RETAINED-REASSERT-WITHIN-HORIZON] (spec 46, acceptance row SOB-C13).

THE DEFECT. `fleet/roster` publishes only when the computed roster differs from the
last one. The transport gives every retained STATE publish a Message Expiry
Interval of H (24 h when the namespace declares no cadence). A fleet whose roster
does not change for more than H therefore loses the broker's retained copy, and a
late subscriber sees no roster at all.

HOW IT IS TESTED. The REAL `fleet_roster.run` loop runs on a REAL `MQTTTransport`
whose paho client is a fake, backed by a fake broker with a retained store that
HONOURS Message Expiry Interval on one injected clock. The horizon is shortened on
the transport class (`RETAIN_EXPIRY_DEFAULT_S`), so the real `_expiry_for` and
`_send_now` produce the expiry the broker consumes, and the source can only learn
H by asking the bus. The loop's `stop.wait(tick)` is the only place time passes:
it advances the injected clock, which is also the clock the helper reads (the
helper module's clock reference is replaced; no signature of `run` changes).
"""
from __future__ import annotations

import json
import os
import sys

import pytest
from . import _local_clock  # the shared fake-clock sleep patch: module-local, never the global time.sleep

from composeio import source_bus
from composeio.bus import ComposeIOBus
from composeio.transport_mqtt import MQTTTransport

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PUB = os.path.join(_REPO, "compose_projects", "intelligence", "publisher")
if _PUB not in sys.path:
    sys.path.insert(0, _PUB)
import fleet_roster                                              # noqa: E402

TOPIC = "composeio/global/fleet/roster"
TICK = 1.0          # the source's periodic tick, seconds of injected time
H = 90              # the shortened horizon; H/3 = 30 s = 30 ticks


# --------------------------------------------------------------------------- #
# The instruments: an injected clock, a broker that honours expiry, a paho fake
# --------------------------------------------------------------------------- #
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeBroker:
    """A retained store that honours Message Expiry Interval on the injected clock.

    A second retained publish on a topic replaces payload AND expiry; a read at or
    after store time plus expiry returns nothing; a late subscribe returns the
    retained message with the REMAINING expiry, like a real broker.
    """

    def __init__(self, clock):
        self.clock = clock
        self.store: dict[str, tuple[str, int, float]] = {}
        self.log: list[tuple[float, str, str]] = []     # (time, topic, payload)

    def publish(self, topic, payload, retain, expiry):
        self.log.append((self.clock(), topic, payload))
        if retain:
            self.store[topic] = (payload, int(expiry), self.clock())

    def read(self, topic):
        """(payload, remaining expiry) or None if absent or lapsed."""
        got = self.store.get(topic)
        if got is None:
            return None
        payload, expiry, stored = got
        remaining = expiry - (self.clock() - stored)
        return None if remaining <= 0 else (payload, int(remaining))

    def sends(self, topic):
        return [t for t, tp, _ in self.log if tp == topic]


class FakeClient:
    """paho's surface as the transport uses it, publishing into a FakeBroker."""

    def __init__(self, broker):
        self.broker = broker
        self.foreign = {}

    def publish(self, topic, payload, qos=0, retain=False, properties=None):
        expiry = getattr(properties, "MessageExpiryInterval", None)
        self.broker.publish(topic, payload, retain, expiry)

    def subscribe(self, topic, qos=0, options=None, properties=None):
        pass

    def message_callback_add(self, sub, cb):
        self.foreign[sub] = cb


class FakeStop:
    """`stop.wait(tick)`: the only place time passes. Advances the clock, lets a
    probe sample the world, and returns True once `until` seconds have elapsed."""

    def __init__(self, clock, *, until, probe=None):
        self.clock = clock
        self.t0 = clock()
        self.until = until
        self.probe = probe

    def wait(self, timeout):
        self.clock.t += timeout
        if self.probe is not None:
            self.probe(self.clock.t - self.t0)
        return (self.clock.t - self.t0) >= self.until


@pytest.fixture
def world(monkeypatch):
    clock = Clock()
    broker = FakeBroker(clock)
    monkeypatch.setattr(MQTTTransport, "RETAIN_EXPIRY_DEFAULT_S", H)
    monkeypatch.setattr(source_bus, "_monotonic", clock, raising=False)
    import composeio.transport_mqtt as _tm
    monkeypatch.setattr(_tm, "_monotonic", clock)     # the replay cache reads the same clock
    t = MQTTTransport(broker="test.local", client_id="t")
    client = FakeClient(broker)
    t._client = client
    t._connected = True
    bus = ComposeIOBus(bus_id="console", global_transport=t)

    class W:
        pass
    w = W()
    w.clock, w.broker, w.transport, w.client, w.bus = clock, broker, t, client, bus
    return w


def _run_roster(w, *, until, probe=None, tick=TICK):
    stop = FakeStop(w.clock, until=until, probe=probe)
    rc = fleet_roster.run("", bus=w.bus, stop=stop, publish_s=tick,
                          hosted_ids=["x"])
    assert rc == 0
    return stop


def _exp(payload):
    return json.loads(payload)["exp"]


def _check_gaps(sends, horizon, tick):
    """The re-send rule: every gap at most H/3, and at least H/3 minus two ticks."""
    gaps = [b - a for a, b in zip(sends, sends[1:])]
    assert gaps, "no re-send happened at all"
    third = horizon / 3.0
    for g in gaps:
        assert g <= third + 1e-9, f"gap {g} exceeds H/3={third}"
        assert g >= third - 2 * tick - 1e-9, f"gap {g} below H/3-2tick (a storm)"
    return gaps


# --------------------------------------------------------------------------- #
# 0. The instruments can fail
# --------------------------------------------------------------------------- #
def test_the_fake_broker_expires_an_unrenewed_copy(world):
    """Negative control: one publish and no further sends, absent after H. A broker
    double that cannot expire is an instrument that can only report success."""
    world.transport.send(_state("a", 1))
    assert world.broker.read("composeio/global/a") is not None
    world.clock.t += H - 1
    assert world.broker.read("composeio/global/a") is not None
    world.clock.t += 1
    assert world.broker.read("composeio/global/a") is None


def _state(ns, value):
    from composeio.transport import BusMessage, MessageType
    return BusMessage(namespace=ns, value=value, type=MessageType.STATE,
                      scope="global")


# --------------------------------------------------------------------------- #
# 1. The requirement
# --------------------------------------------------------------------------- #
def test_unchanged_roster_is_still_retained_after_one_horizon(world):
    seen = {}

    def probe(el):
        if el in (H, H + 1):
            seen[el] = world.broker.read(TOPIC)
    _run_roster(world, until=H + 2, probe=probe)
    assert seen[H] is not None, "retained roster absent at 1.0 H"
    assert seen[H + 1] is not None


def test_unchanged_roster_stays_retained_across_three_horizons(world):
    samples = []
    _run_roster(world, until=3 * H + 2,
                probe=lambda el: samples.append((el, world.broker.read(TOPIC))))
    missing = [el for el, got in samples if got is None]
    assert not missing, f"retained roster absent at {missing[:5]}"
    for at in (1.0 * H, 1.5 * H, 3.0 * H):
        assert any(el == at for el, _ in samples)


def test_resend_gap_never_exceeds_a_third_of_the_horizon_and_is_not_a_storm(world):
    _run_roster(world, until=3 * H + 2)
    sends = world.broker.sends(TOPIC)
    assert len(sends) >= 8, f"expected about 9 sends in 3 H, got {len(sends)}"
    _check_gaps(sends[1:], H, TICK)          # the forced first send precedes the series
    assert sends[1] - sends[0] <= H / 3.0 + 1e-9


def test_resend_gap_holds_when_the_tick_does_not_divide_the_third(world):
    """A 7 s tick against H/3 = 30 s: a due-test that waits for the full H/3 (not H/3
    minus a tick) would re-send at 35 s and break the rule."""
    _run_roster(world, until=3 * H + 8, tick=7.0)
    sends = world.broker.sends(TOPIC)
    _check_gaps(sends[1:], H, 7.0)
    assert sends[1] - sends[0] <= H / 3.0 + 1e-9


def test_a_stopped_source_copy_expires_one_horizon_after_its_last_send(world):
    _run_roster(world, until=0.5 * H)        # the source stops at 0.5 H
    last = world.broker.sends(TOPIC)[-1]
    world.clock.t = last + H - 1
    assert world.broker.read(TOPIC) is not None, "lapsed before last send + H"
    world.clock.t = last + H
    assert world.broker.read(TOPIC) is None, "a dead source's copy must still lapse"


def test_a_late_subscriber_gets_the_roster_with_age_at_most_a_third_of_the_horizon(world):
    ages = []

    def probe(el):
        if el == 2.5 * H:
            payload, remaining = world.broker.read(TOPIC)
            ages.append(_exp(payload) - remaining)
    _run_roster(world, until=3 * H, probe=probe)
    assert ages, "probe never ran at 2.5 H"
    assert ages[0] <= H / 3.0 + 1e-9, f"age {ages[0]} exceeds H/3"


def test_horizon_is_read_from_the_transport_not_copied(world, monkeypatch):
    """Two different horizons on the SAME unchanged source: the re-send gap follows
    the transport. A hardcoded 8 h (or a constant copied into the source) would give
    the same gap both times."""
    _run_roster(world, until=2 * H)
    gap_a = _check_gaps(world.broker.sends(TOPIC)[1:], H, TICK)[0]
    assert source_bus.retain_horizon_s(world.bus, "fleet/roster") == H

    clock = Clock()
    broker = FakeBroker(clock)
    monkeypatch.setattr(MQTTTransport, "RETAIN_EXPIRY_DEFAULT_S", 2 * H)
    monkeypatch.setattr(source_bus, "_monotonic", clock, raising=False)
    t = MQTTTransport(broker="test.local", client_id="t2")
    t._client, t._connected = FakeClient(broker), True
    w2 = type("W", (), {})()
    w2.clock, w2.broker, w2.bus = clock, broker, ComposeIOBus(
        bus_id="console2", global_transport=t)
    _run_roster(w2, until=4 * H)
    gap_b = _check_gaps(broker.sends(TOPIC)[1:], 2 * H, TICK)[0]
    assert gap_b > gap_a * 1.5, (gap_a, gap_b)
    assert source_bus.retain_horizon_s(w2.bus, "fleet/roster") == 2 * H


def test_a_changed_roster_still_publishes_at_once(world):
    """A roster that CHANGES publishes in the same instant, not at the next
    re-send. The heartbeat is fed to the source's own `_on_alive` (the callback it
    registered through `subscribe_foreign`) in the topic shape `ingest` accepts;
    the roster's filter and its id parse are one definition (the heartbeat-id fix)."""
    seen = {}

    def probe(el):
        if el == 5:
            cb = world.transport._foreign_subs[fleet_roster.ALIVE_FILTER][0]
            seen["n"] = len(world.broker.sends(TOPIC))
            cb("intelligence/zeta/channel/alive",
               json.dumps({"pid": 7, "instance": "i1"}).encode())
            seen["after"] = len(world.broker.sends(TOPIC))
            seen["when"] = world.broker.sends(TOPIC)[-1] - world.clock.t
    _run_roster(world, until=10, probe=probe)
    assert seen["after"] == seen["n"] + 1, "a changed roster did not publish at once"
    assert seen["when"] == 0, "the change was not sent at the moment it happened"
    payload = [p for _, tp, p in world.broker.log if tp == TOPIC][-1]
    assert json.loads(payload)["val"][0]["id"] == "zeta"


# --------------------------------------------------------------------------- #
# 2. The planted faults: the harness must DETECT each one
# --------------------------------------------------------------------------- #
def _stub_loop(w, *, every):
    """A source loop that publishes the roster on a schedule `every` seconds of
    injected time (None = only on change, today's loop)."""
    b = w.bus
    source_bus.declare(b, fleet_roster.ROSTER_NS, scope=fleet_roster.Scope.GLOBAL,
                       source="stub")
    b.publish_state(fleet_roster.ROSTER_NS, [], source="stub")
    stop = FakeStop(w.clock, until=3 * H + 2)
    last = w.clock()
    while not stop.wait(TICK):
        if every is not None and w.clock() - last >= every:
            b.publish_state(fleet_roster.ROSTER_NS, [], source="stub")
            last = w.clock()


def test_planted_change_only_source_is_caught_by_expiry(world):
    """Today's loop (publish only when the roster differs) reproduces the measured
    defect: the copy is ABSENT after H."""
    _stub_loop(world, every=None)
    assert world.broker.read(TOPIC) is None
    assert len(world.broker.sends(TOPIC)) == 1


def test_planted_slow_resender_is_caught_by_the_gap_check(world):
    """A stub that re-sends every 0.5 H keeps the copy alive (so the expiry check
    passes) and still breaks the rule: the gap assertion must fail it."""
    _stub_loop(world, every=0.5 * H)
    assert world.broker.read(TOPIC) is not None, "the plant should survive expiry"
    with pytest.raises(AssertionError, match="exceeds H/3"):
        _check_gaps(world.broker.sends(TOPIC), H, TICK)


# --------------------------------------------------------------------------- #
# 3. The accessor and the shared helper, directly
# --------------------------------------------------------------------------- #
def test_horizon_reader_returns_the_smallest_global_horizon(monkeypatch):
    class T:
        def __init__(self, h):
            self.h = h
            self.transport_id = f"t-{h}"  # composebus 0.1.6 REQ-TRANSPORT-ID: a transport_id is unique per bus.

        def retain_horizon_s(self, ns):
            return self.h
    bus = ComposeIOBus(bus_id="b", global_transport=T(100))
    bus.attach_connector(T(40), "global")
    bus.attach_connector(T(None), "global")
    assert source_bus.retain_horizon_s(bus, "any") == 40.0
    assert source_bus.retain_horizon_s(ComposeIOBus(bus_id="c"), "any") is None


def test_declared_cadence_changes_the_horizon_the_accessor_reports(world):
    world.transport.declare_refresh_intervals({"fast/ns": 10.0})
    assert source_bus.retain_horizon_s(world.bus, "fast/ns") == 30.0     # 3 x interval
    assert source_bus.retain_horizon_s(world.bus, "other/ns") == H


def test_helper_is_never_due_without_a_horizon_or_before_a_first_send(world, capsys):
    class NoAnswer:
        pass
    h = source_bus.RetainedReassert(NoAnswer(), "x", tick_s=1.0)
    h.sent()
    world.clock.t += 10 ** 6
    assert h.due() is False                         # a bus that cannot answer
    assert h.due() is False
    err = capsys.readouterr().err
    # Loud, once, at CONSTRUCTION, naming the composebus version and file
    assert err.count("cannot read the retain horizon") == 1, err
    assert "composebus" in err and "OFF" in err, err
    h2 = source_bus.RetainedReassert(world.bus, "x", tick_s=1.0)
    assert h2.due() is False                        # before the first send
    h2.sent()
    world.clock.t += H / 3.0 - 1.0 - 0.01
    assert h2.due() is False
    world.clock.t += 0.02
    assert h2.due() is True


# --------------------------------------------------------------------------- #
# 4. The multi-writer row: two writers on one namespace
# --------------------------------------------------------------------------- #
_PUB2 = os.path.join(_REPO, "compose_projects", "intelligence", "publisher")
if _PUB2 not in sys.path:
    sys.path.insert(0, _PUB2)
import deliverable_watcher                                       # noqa: E402
import deliverable_monitor                                       # noqa: E402

_MOD = "deliverable/modified"
_MOD_TOPIC = "composeio/global/deliverable/modified"


def _alert(name):
    return {"path": f"docs/{name}", "name": name, "node_id": name, "change": "modified"}


def _two_writer_sequence(world, monkeypatch, tmp_path):
    """The REAL deliverable_watcher.run emits x.md at t+1; at t+10 the REAL
    deliverable_monitor publishes y.md on the same bus; the watcher keeps running
    to 3 H/3 later, past its due re-send. Returns the wire as (src, name) in order."""
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))
    n = {"c": 0}

    def diff(prev, cur):
        n["c"] += 1
        return [_alert("x.md")] if n["c"] == 1 else []
    monkeypatch.setattr(deliverable_watcher, "diff_snapshots", diff)
    monkeypatch.setattr(deliverable_watcher, "snapshot", lambda ledger: {})
    monkeypatch.setattr(deliverable_watcher.Ledger, "load", staticmethod(lambda p: None))

    def sleep(s):
        world.clock.t += s
        if world.clock.t == 1010.0:
            deliverable_monitor._emit(world.bus, _MOD, _alert("y.md"))
    _local_clock.install(monkeypatch, deliverable_watcher, sleep)
    deliverable_watcher.run(str(tmp_path / "l.md"), "", 1.0, _loops=50,
                            persist=lambda *a: None, bus=world.bus)
    return [(json.loads(p)["src"], json.loads(p)["val"]["name"])
            for _, tp, p in world.broker.log if tp == _MOD_TOPIC]


def _row(wire):
    assert wire == [("deliverable-watcher", "x.md"), ("deliverable-monitor", "y.md")], \
        f"the first source re-sent over the second writer's value: {wire}"


def test_a_source_does_not_resend_after_another_writer_has_written_the_namespace(
        world, monkeypatch, tmp_path):
    _row(_two_writer_sequence(world, monkeypatch, tmp_path))


def test_the_two_writer_row_is_immune_to_another_thread_sleeping(world, monkeypatch, tmp_path):
    """The row drives ITS OWN clock: a thread that calls the global `time.sleep` while the sequence runs
    (as any helper thread, or a `ps` probe's wait loop on a loaded runner, does) must not move it.
    PR 81's CI failed on exactly this: the test replaced the global `time.sleep`."""
    import threading
    import time as _time
    stop, real_sleep = threading.Event(), _time.sleep

    def sleeper():
        while not stop.is_set():
            _time.sleep(0.001)          # resolved at call time, so it hits whatever the test installed
            real_sleep(0.001)
    t = threading.Thread(target=sleeper, daemon=True)
    t.start()
    try:
        _row(_two_writer_sequence(world, monkeypatch, tmp_path))
    finally:
        stop.set()
        t.join(5)
        assert not t.is_alive()


def test_a_source_without_a_multi_writer_guard_fails_the_two_writer_row(
        world, monkeypatch, tmp_path):
    """Negative control: a helper gated only by the due-test (the guard removed) is put
    through the same sequence and the row must FAIL it (the stub's re-send replaces
    y.md with x.md). A suite on which this passes is not an instrument."""
    class Unguarded(source_bus.RetainedReassert):
        @property
        def superseded(self):
            return False

        @superseded.setter
        def superseded(self, v):
            pass
    monkeypatch.setattr(source_bus, "RetainedReassert", Unguarded)
    monkeypatch.setattr(deliverable_watcher.source_bus, "RetainedReassert", Unguarded)
    wire = _two_writer_sequence(world, monkeypatch, tmp_path)
    with pytest.raises(AssertionError, match="re-sent over"):
        _row(wire)
    assert wire[-1] == ("deliverable-watcher", "x.md")


# --------------------------------------------------------------------------- #
# 5. The guard's three rules (retained is not a write; own = envelope; not by name)
# --------------------------------------------------------------------------- #
import threading                                                 # noqa: E402
import types as _types                                           # noqa: E402

_GNS = "g/ns"
_GTOPIC = "composeio/global/g/ns"


class _VariantGuard(source_bus.RetainedReassert):
    """The helper with ONE of its rules removed, to prove each row can fail.
    mode: "retained" counts a retained delivery as a write; "own" counts its own
    echo as foreign (no envelope match); "name" recognises itself by source name."""
    mode = "ok"

    def _is_retained(self, msg):
        return False if self.mode == "retained" else super()._is_retained(msg)

    def _known_own(self, envelope):
        if self.mode == "own":
            return False
        if self.mode == "name" and envelope[0] == self._source:
            return True
        return super()._known_own(envelope)


def _variant(mode):
    return type("V_" + mode, (_VariantGuard,), {"mode": mode})


def _guard_world(world, cls):
    t = world.transport
    world.bus._wire_transport_incoming(t)
    h = cls(world.bus, _GNS, tick_s=1.0, source="A")
    h.send(lambda: world.bus.publish_state(_GNS, 1, source="A"))
    return t, h


def _inbound(t, *, src, seq, ts, retained, val=9, remaining=None):
    from composeio.transport import BusMessage, MessageType
    body = BusMessage(namespace=_GNS, type=MessageType.STATE, value=val, source=src,
                      scope="global", sequence=seq, timestamp=ts).to_json()
    body["exp"] = H
    t._on_message(None, None, _types.SimpleNamespace(
        topic=_GTOPIC, retain=retained, payload=json.dumps(body).encode(),
        properties=_types.SimpleNamespace(MessageExpiryInterval=remaining)))


def _resends_when_due(world, h):
    world.clock.t += H / 3.0 - 1.0
    return h.try_resend(lambda: world.bus.publish_state(_GNS, 1, source="A"))


def _stale_retained_row(world, cls):
    t, h = _guard_world(world, cls)
    _inbound(t, src="deliverable-monitor", seq=3, ts=5.0, retained=True, remaining=H - 5)
    assert _resends_when_due(world, h), "an old retained foreign value stopped renewal"


def _replay_echo_row(world, cls):
    t, h = _guard_world(world, cls)
    orig = json.loads([p for _, tp, p in world.broker.log if tp == _GTOPIC][-1])
    _inbound(t, src=orig["src"], seq=orig["seq"], ts=orig["ts"], retained=False,
             val=orig["val"])                              # the broker's echo of the original
    world.clock.t += 1.0
    t._on_connect(t._client, None, {}, 0)                  # the reconnect replay
    assert t.health()["retained_replayed"] == 1, "the replay did not run"
    replayed = [p for _, tp, p in world.broker.log if tp == _GTOPIC][-1]
    d = json.loads(replayed)
    _inbound(t, src=d["src"], seq=d["seq"], ts=d["ts"], retained=False, val=d["val"])
    assert _resends_when_due(world, h), "the replay's own echo stopped renewal"


def _same_name_row(world, cls):
    t, h = _guard_world(world, cls)
    before = len([1 for _, tp, _ in world.broker.log if tp == _GTOPIC])
    _inbound(t, src="A", seq=777, ts=2e9, retained=False, val=2)   # the other copy, newer
    assert not _resends_when_due(world, h), "a copy re-sent over the other copy's newer value"
    assert len([1 for _, tp, _ in world.broker.log if tp == _GTOPIC]) == before
    h.send(lambda: world.bus.publish_state(_GNS, 3, source="A"))  # its OWN next value
    assert _resends_when_due(world, h), "re-sends did not resume after the source's own value"


def test_an_old_foreign_value_delivered_retained_after_a_broker_restart_does_not_stop_renewal(world):
    _stale_retained_row(world, source_bus.RetainedReassert)


def test_a_guard_that_counts_retained_deliveries_fails_the_stale_retained_row(world):
    with pytest.raises(AssertionError, match="stopped renewal"):
        _stale_retained_row(world, _variant("retained"))


def test_the_reconnect_replay_echo_does_not_stop_renewal(world):
    _replay_echo_row(world, source_bus.RetainedReassert)


def test_a_guard_that_counts_its_own_messages_as_foreign_fails_the_replay_echo_row(world):
    with pytest.raises(AssertionError, match="echo stopped renewal"):
        _replay_echo_row(world, _variant("own"))


def test_two_copies_with_one_source_name_never_overwrite_each_other(world):
    _same_name_row(world, source_bus.RetainedReassert)


def test_a_guard_that_keys_identity_by_name_fails_the_same_name_row(world):
    with pytest.raises(AssertionError, match="over the other copy"):
        _same_name_row(world, _variant("name"))


def _foreign_write_during_the_step(world, t, h):
    """A foreign live write on ANOTHER thread arrives while the re-send step holds the
    helper's lock: it waits, and lands right after the step. Returns the wire count
    of the namespace after the step."""
    started = threading.Event()
    th = threading.Thread(target=lambda: (started.set(),
                                          _inbound(t, src="B", seq=5, ts=2e9, retained=False)))

    def publish():
        th.start()
        started.wait(2)
        world.bus.publish_state(_GNS, 1, source="A")
    world.clock.t += H / 3.0 - 1.0
    assert h.try_resend(publish)
    th.join(5)
    return len([1 for _, tp, _ in world.broker.log if tp == _GTOPIC])


def test_a_foreign_write_landing_inside_the_resend_step_is_not_erased_by_the_resend(world):
    """The foreign write waits out the step and then sets the quiet flag; the re-send
    itself must not clear it. Asserts the flag AND the wire: no further re-send goes
    over the newer value."""
    t, h = _guard_world(world, source_bus.RetainedReassert)
    n = _foreign_write_during_the_step(world, t, h)
    assert h.superseded, "the re-send erased another writer's newer value from the guard"
    world.clock.t += H
    assert h.try_resend(lambda: pytest.fail("re-sent over a newer foreign write")) is False
    assert len([1 for _, tp, _ in world.broker.log if tp == _GTOPIC]) == n


def test_the_two_writer_row_first_half_the_value_stays_the_other_writers(
        world, monkeypatch, tmp_path):
    _row(_two_writer_sequence(world, monkeypatch, tmp_path))


# --------------------------------------------------------------------------- #
# 6. The own-publish window: nesting, a foreign write inside it, the lock, memory
# --------------------------------------------------------------------------- #
def _bare_bus(world):
    return world.bus


def _publish_as(world, name, value, src):
    world.bus.publish_state(name, value, source=src)


def test_nested_before_a_monitor_writing_the_namespace_inside_the_window_is_another_writer(world):
    """QA's nested_before: a bus monitor registered BEFORE the helper sees A's x and, on
    the same thread, publishes y as B. y is another writer's newer value: A must not
    re-send over it."""
    fired = []

    def mon(msg):
        if msg.namespace == _GNS and msg.source == "A" and not fired:
            fired.append(1)
            world.bus.publish_state(_GNS, "y", source="B")
    world.bus.on_message(mon)
    h = source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0, source="A")
    h.send(lambda: world.bus.publish_state(_GNS, "x", source="A"))
    assert fired and h.superseded, "B's nested newer write was taken as A's own"
    world.clock.t += H
    assert h.try_resend(lambda: pytest.fail("re-sent over B's newer value")) is False


def test_nested_after_the_same_with_the_monitor_registered_after_the_helper(world):
    h = source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0, source="A")
    fired = []

    def mon(msg):
        if msg.namespace == _GNS and msg.source == "A" and not fired:
            fired.append(1)
            world.bus.publish_state(_GNS, "y", source="B")
    world.bus.on_message(mon)
    h.send(lambda: world.bus.publish_state(_GNS, "x", source="A"))
    assert fired and h.superseded


def test_a_foreign_message_older_on_the_wire_than_the_own_one_does_not_silence(world):
    """The subscriber path: y reaches the helper with a LOWER seq than x (it was
    published first), so x is the newer value and re-sending it is right."""
    from composeio.transport import BusMessage, MessageType
    h = source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0, source="A")

    def publish():
        h._on_seen(BusMessage(namespace=_GNS, type=MessageType.STATE, value="y", source="B",
                              scope="global", sequence=10))
        h._on_seen(BusMessage(namespace=_GNS, type=MessageType.STATE, value="x", source="A",
                              scope="global", sequence=11))
    h.send(publish)
    assert not h.superseded


def test_reentrant_try_a_nested_send_inside_a_resend_keeps_the_outer_window_open(world):
    """QA's reentrant_try: during A's re-send a monitor calls h.send with A's new value.
    The inner window must restore the outer one; otherwise the outer message is seen
    outside any window and A silences itself on its own newest value."""
    fired = []
    holder = {}

    def mon(msg):     # registered BEFORE the helper, so it runs before the helper sees the message
        if msg.namespace == _GNS and msg.source == "A" and msg.value == "x" and holder.get("go") and not fired:
            fired.append(1)
            holder["h"].send(lambda: world.bus.publish_state(_GNS, "x2", source="A"))
    world.bus.on_message(mon)
    h = holder["h"] = source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0, source="A")
    h.send(lambda: world.bus.publish_state(_GNS, "x", source="A"))
    holder["go"] = True
    world.clock.t += H / 3.0 - 1.0
    assert h.try_resend(lambda: world.bus.publish_state(_GNS, "x", source="A"))
    assert fired and not h.superseded, "the nested send closed the outer window"
    world.clock.t += H / 3.0
    assert h.try_resend(lambda: world.bus.publish_state(_GNS, "x2", source="A")), \
        "A's own newest value is no longer renewed"


def test_stall_the_monitor_takes_the_helper_lock_so_a_foreign_write_cannot_slip_into_a_slow_send(world):
    """QA's stall input (kills a monitor that takes no lock): A's publish is slow, and a
    foreign write on another thread arrives during it. It must wait out the window and
    then be counted, not be erased by A's own new-value clear."""
    t, h = _guard_world(world, source_bus.RetainedReassert)
    started, done = threading.Event(), threading.Event()

    def foreign():
        started.set()
        _inbound(t, src="B", seq=50, ts=2e9, retained=False)
        done.set()
    th = threading.Thread(target=foreign)

    def slow_publish():
        th.start()
        started.wait(2)
        import time as _t
        _t.sleep(0.2)                    # the foreign write arrives while we hold the lock
        assert not done.is_set(), "the foreign write was processed inside the window"
        world.bus.publish_state(_GNS, 2, source="A")
    h.send(slow_publish)
    th.join(5)
    assert done.is_set() and h.superseded, "the foreign write during a slow send was lost"


def test_two_back_to_back_sends_with_the_echo_leaking_keep_the_source_renewing(world):
    """QA's echo2 (kills an own memory of 1): A sends x then x3 back to back; the broker's
    echoes of BOTH arrive afterwards (the bus's self-echo memory off). Both envelopes must
    still be known, so neither echo silences A."""
    t, h = _guard_world(world, source_bus.RetainedReassert)
    h.send(lambda: world.bus.publish_state(_GNS, "x3", source="A"))
    sent = [json.loads(p) for _, tp, p in world.broker.log if tp == _GTOPIC][-2:]
    for d in sent:
        world.bus._emitted_fingerprints.clear()          # the self-echo memory off
        _inbound(t, src=d["src"], seq=d["seq"], ts=d["ts"], retained=False, val=d["val"])
    assert not h.superseded, "an echo of A's own earlier send silenced A"
    world.clock.t += H / 3.0 - 1.0
    assert h.try_resend(lambda: world.bus.publish_state(_GNS, "x3", source="A"))


def test_a_guarded_helper_refuses_sent_loudly(world):
    h = source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0, source="A")
    with pytest.raises(RuntimeError, match="never sent"):
        h.sent()
    source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0).sent()      # unguarded: fine


def test_a_newer_foreign_write_nested_in_a_resend_is_not_erased_by_the_resend(world):
    """A re-send's own publish makes a bus monitor write the namespace as B (newer on the
    wire): the helper goes quiet, and the re-send's end must not clear that."""
    h = source_bus.RetainedReassert(world.bus, _GNS, tick_s=1.0, source="A")
    h.send(lambda: world.bus.publish_state(_GNS, "x", source="A"))
    fired = []

    def mon(msg):
        if msg.namespace == _GNS and msg.source == "A" and not fired:
            fired.append(1)
    world.clock.t += H / 3.0 - 1.0

    def resend():
        world.bus.publish_state(_GNS, "x", source="A")
        world.bus.publish_state(_GNS, "y", source="B")        # newer on the wire, inside the window
    assert h.try_resend(resend)
    assert h.superseded, "the re-send erased a newer foreign write seen inside its window"
