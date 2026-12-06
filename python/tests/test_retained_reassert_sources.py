"""The two other change-only retained STATE sources re-send within the horizon.

[SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-RETAINED-REASSERT-WITHIN-HORIZON]: the audit
found `transcript_publisher` (`self/avatar/expression`, published on a transition
only) and `deliverable_watcher` (`deliverable/new` and `deliverable/modified`,
published when a file's content hash changes) as change-gated GLOBAL STATE
sources. Each now renews its unchanged value through the shared
`source_bus.RetainedReassert`, the same helper `fleet_roster` uses.

Same instruments as test_retained_reassert.py: the REAL `run` loop of each source,
a REAL `MQTTTransport` on a fake paho client, a fake broker whose retained store
honours Message Expiry Interval on one injected clock, and H shortened on the
transport class. Time passes only where the source's own loop waits.
"""
from __future__ import annotations

import json
import os
import sys
import types

import pytest
from . import _local_clock  # the shared fake-clock sleep patch: module-local, never the global time.sleep

from composeio import source_bus
from composeio.bus import ComposeIOBus
from composeio.transport_mqtt import MQTTTransport

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PUB = os.path.join(_REPO, "compose_projects", "intelligence", "publisher")
if _PUB not in sys.path:
    sys.path.insert(0, _PUB)
import deliverable_watcher                                       # noqa: E402
import transcript_publisher                                      # noqa: E402

H = 90                       # shortened horizon; H/3 = 30 s


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeBroker:
    def __init__(self, clock):
        self.clock = clock
        self.store = {}
        self.log = []

    def publish(self, topic, payload, retain, expiry):
        self.log.append((self.clock(), topic, payload))
        if retain:
            self.store[topic] = (payload, int(expiry), self.clock())

    def read(self, topic):
        got = self.store.get(topic)
        if got is None:
            return None
        payload, expiry, stored = got
        remaining = expiry - (self.clock() - stored)
        return None if remaining <= 0 else (payload, int(remaining))

    def sends(self, topic):
        return [t for t, tp, _ in self.log if tp == topic]


class FakeClient:
    def __init__(self, broker):
        self.broker = broker

    def publish(self, topic, payload, qos=0, retain=False, properties=None):
        self.broker.publish(topic, payload, retain,
                            getattr(properties, "MessageExpiryInterval", None))

    def subscribe(self, *a, **k):
        pass

    def message_callback_add(self, *a):
        pass


@pytest.fixture
def world(monkeypatch, tmp_path):
    clock = Clock()
    broker = FakeBroker(clock)
    monkeypatch.setattr(MQTTTransport, "RETAIN_EXPIRY_DEFAULT_S", H)
    monkeypatch.setattr(source_bus, "_monotonic", clock, raising=False)
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))
    t = MQTTTransport(broker="test.local", client_id="t")
    t._client, t._connected = FakeClient(broker), True
    w = types.SimpleNamespace(clock=clock, broker=broker,
                              bus=ComposeIOBus(bus_id="console", global_transport=t),
                              tmp=tmp_path)
    return w


def _gaps_ok(sends, tick):
    gaps = [b - a for a, b in zip(sends, sends[1:])]
    assert gaps, "no re-send happened"
    for g in gaps:
        assert g <= H / 3.0 + 1e-9, f"gap {g} exceeds H/3"
        assert g >= H / 3.0 - 2 * tick - 1e-9, f"gap {g} is a storm"


# ---------------------------------------------------------------------------
# transcript_publisher: self/avatar/expression
# ---------------------------------------------------------------------------
AV_TOPIC = "composeio/global/self/avatar/expression"


def _fake_tail_follow(monkeypatch, world, *, seconds, probe=None):
    """`follow_lines` that yields no lines and calls the source's own idle hook
    once per injected second, so time passes only where the source waits."""
    def follow_lines(fh, poll_s=0.5, on_idle=None):
        for _ in range(seconds):
            world.clock.t += 1.0
            if on_idle is not None:
                on_idle()
            if probe is not None:
                probe(world.clock.t)
        return
        yield                                            # pragma: no cover
    mod = types.ModuleType("tail_follow")
    mod.follow_lines = follow_lines
    monkeypatch.setitem(sys.modules, "tail_follow", mod)


def _run_avatar(world, monkeypatch, *, seconds, probe=None):
    jl = world.tmp / "t.jsonl"
    jl.write_text("")
    _fake_tail_follow(monkeypatch, world, seconds=seconds, probe=probe)
    assert transcript_publisher.run(str(jl), "x", "", bus=world.bus) == 0


def test_an_unchanged_avatar_expression_is_still_retained_across_three_horizons(world, monkeypatch):
    samples = []
    _run_avatar(world, monkeypatch, seconds=3 * H + 2,
                probe=lambda now: samples.append(world.broker.read(AV_TOPIC)))
    assert samples and all(s is not None for s in samples), \
        "the retained avatar expression lapsed while its source was alive"
    _gaps_ok(world.broker.sends(AV_TOPIC), transcript_publisher.AVATAR_POLL_S)


def test_a_stopped_avatar_source_copy_still_expires(world, monkeypatch):
    _run_avatar(world, monkeypatch, seconds=int(0.5 * H))
    last = world.broker.sends(AV_TOPIC)[-1]
    world.clock.t = last + H
    assert world.broker.read(AV_TOPIC) is None


# ---------------------------------------------------------------------------
# deliverable_watcher: deliverable/modified (and /new)
# ---------------------------------------------------------------------------
ALERT = {"path": "docs/a.md", "name": "a.md", "node_id": "n1", "change": "modified"}
MOD_TOPIC = "composeio/global/deliverable/modified"


def _run_watcher(world, monkeypatch, *, cycles, interval=1.0, probe=None):
    calls = {"n": 0}

    def diff(prev, cur):
        calls["n"] += 1
        return [dict(ALERT)] if calls["n"] == 1 else []
    monkeypatch.setattr(deliverable_watcher, "diff_snapshots", diff)
    monkeypatch.setattr(deliverable_watcher, "snapshot", lambda ledger: {})
    monkeypatch.setattr(deliverable_watcher.Ledger, "load",
                        staticmethod(lambda p: None))

    def sleep(s):
        world.clock.t += s
        if probe is not None:
            probe(world.clock.t)
    _local_clock.install(monkeypatch, deliverable_watcher, sleep)
    deliverable_watcher.run(str(world.tmp / "ledger.md"), "", interval,
                            _loops=cycles, persist=lambda *a: None, bus=world.bus)


def test_an_unchanged_alert_is_still_retained_across_three_horizons(world, monkeypatch):
    samples = []
    _run_watcher(world, monkeypatch, cycles=3 * H + 2,
                 probe=lambda now: samples.append(world.broker.read(MOD_TOPIC)))
    # the first sleep precedes the first cycle (which emits the one alert)
    assert all(s is not None for s in samples[1:]), "the retained alert lapsed"
    _gaps_ok(world.broker.sends(MOD_TOPIC), 1.0)
    assert json.loads(world.broker.read(MOD_TOPIC)[0])["val"] == ALERT, \
        "the renewed value must be the alert, unchanged"


def test_a_namespace_that_never_alerted_is_not_invented(world, monkeypatch):
    _run_watcher(world, monkeypatch, cycles=H)
    assert world.broker.sends("composeio/global/deliverable/new") == []
