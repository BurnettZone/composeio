"""A ComposeApp crossover forwards EVERY state receipt, not only a change — [APP-ARCH-CROSSOVER].

`Namespace.publish_state` stamps a receipt on every publish but notifies its subscribers
only when `new != old` ([CXC-FRESH-RECEIPT]).  A crossover that rides the subscriber callback
therefore forwards a steady signal ONCE and then falls silent, so the far receiver — which counts
age from the last receipt — condemns a healthy publisher as stale.  A connector forwards by scope
and encodes; it never decides that a repeat is not worth forwarding
([DX-CONNECTOR-FORWARDS-NEVER-TRANSFORMS], [DX-BRIDGE-ONE-CONTRACT-ASYMMETRY-FIRST]).

⛔ THE NEGATIVE CONTROLS ARE THE POINT.  "Repeats cross" is asserted from both sides: a change still
crosses once, events still cross, the bidirectional guard still stops a loop, and a publisher that
really stops still goes stale on the far side.  No broker, no network: an in-process wire.
"""
from __future__ import annotations

import json
import logging
import threading

import pytest

from composebus.transport import BusMessage, MessageType, Transport
from composeio.app import ComposeApp
from composeio.bus import ComposeIOBus
from composeio.freshness import Verdict

INTERVAL = 5.0


class Wire:
    """An in-process medium: everything sent by one port is offered to every other port."""

    def __init__(self) -> None:
        self.ports: list["Port"] = []
        self.log: list[BusMessage] = []

    def states(self, ns: str, source: str | None = None) -> list[BusMessage]:
        return [m for m in self.log
                if m.namespace == ns and m.type == MessageType.STATE
                and (source is None or m.source == source)]


class Port(Transport):
    def __init__(self, wire: Wire) -> None:
        self.w = wire
        self.alls: list = []
        self.up = False

    def subscribe(self, ns, cb): pass
    def subscribe_pattern(self, p): pass
    def unsubscribe(self, ns, cb): pass
    def subscribe_all(self, cb): self.alls.append(cb)
    def declare_refresh_intervals(self, i): pass

    def send(self, m):
        # through the wire encoding, as a real transport would
        self.w.log.append(BusMessage.from_json(json.loads(json.dumps(m.to_json()))))
        for p in list(self.w.ports):
            if p is not self and p.up:
                for cb in p.alls:
                    cb(BusMessage.from_json(json.loads(json.dumps(m.to_json()))))

    def start(self):
        self.up = True
        self.w.ports.append(self)

    def stop(self):
        self.up = False

    @property
    def is_connected(self):
        return self.up


@pytest.fixture(autouse=True)
def _quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _app(wire: Wire) -> ComposeApp:
    app = ComposeApp("crossover-test")
    app.connect_transport_instance("wire", Port(wire))
    return app


def _far(wire: Wire, clock) -> ComposeIOBus:
    far = ComposeIOBus("far", global_transport=Port(wire), clock=clock)
    far.register_namespace("svc/s", "json", refresh_interval=INTERVAL)
    far.subscribe("svc/s", lambda *a: None)
    far.start(announce_time=False)
    return far


@pytest.mark.parametrize("kind", ["export", "route"])
def test_a_steady_state_crosses_on_every_publish_not_only_on_change(kind):
    wire = Wire()
    app = _app(wire)
    if kind == "export":
        app.register("svc/s", "json", export=True)
        internal, external = "svc/s", "svc/s"
    else:
        app.register("_app/s", "json")
        app.route_external("_app/s", "svc/s")
        internal, external = "_app/s", "svc/s"
    app.start()
    try:
        for _ in range(5):
            app.publish(internal, {"ok": True}, source="healthy-emitter")
        crossed = wire.states(external, source="crossover")
        assert len(crossed) == 5, (
            f"{kind}: 5 identical publishes crossed {len(crossed)} time(s); a repeat is the "
            f"publisher's liveness and must cross ([CXC-FRESH-RECEIPT])")
        assert all(m.value == {"ok": True} for m in crossed)       # forwarded verbatim
    finally:
        app.stop()


def test_a_healthy_steady_publisher_stays_fresh_on_the_far_bus():
    """The symptom: far receiver's verdict, over 95 s of a healthy 5 s emitter."""
    wire, t = Wire(), [0.0]
    app = _app(wire)
    app.register("svc/s", "json", export=True)
    app.start()
    far = _far(wire, lambda: t[0])
    try:
        for i in range(20):
            t[0] = i * INTERVAL
            app.publish("svc/s", {"ok": True}, source="healthy-emitter")
        assert far.get_namespace("svc/s").verdict is Verdict.FRESH
        # NEGATIVE CONTROL: the instrument can say stale.  The emitter stops; 3 x interval later it is.
        t[0] += 3 * INTERVAL - 1
        assert far.get_namespace("svc/s").verdict is Verdict.FRESH
        t[0] += 2
        assert far.get_namespace("svc/s").verdict is Verdict.STALE
    finally:
        far.stop()
        app.stop()


def test_a_repeat_crosses_in_the_import_direction_too():
    wire = Wire()
    app = _app(wire)
    app.import_namespace("svc/in", "local/in")
    app.start()
    far = ComposeIOBus("far", global_transport=Port(wire))
    far.start(announce_time=False)
    seen: list[BusMessage] = []
    app.internal_bus.on_message(lambda m: seen.append(m))
    try:
        for _ in range(4):
            far.publish_state("svc/in", {"v": 1}, source="far-emitter")
        got = [m for m in seen if m.namespace == "local/in" and m.type == MessageType.STATE]
        assert len(got) == 4 and all(m.source == "crossover" for m in got)
    finally:
        far.stop()
        app.stop()


def test_a_change_still_crosses_once_and_events_still_cross():
    wire = Wire()
    app = _app(wire)
    app.register("svc/s", "json", export=True)
    app.start()
    try:
        app.publish("svc/s", {"n": 1}, source="emitter")
        app.publish("svc/s", {"n": 2}, source="emitter")
        assert [m.value for m in wire.states("svc/s", "crossover")] == [{"n": 1}, {"n": 2}]
        app.publish_event("svc/s", "ping", {"a": 1})
        ev = [m for m in wire.log if m.namespace == "svc/s" and m.type == MessageType.EVENT]
        assert len(ev) == 1 and ev[0].source == "crossover"
    finally:
        app.stop()


def test_bidirectional_crossover_still_has_no_feedback_loop():
    """Repeats must not turn the [APP-C7] guard into an amplifier."""
    wire = Wire()
    app = _app(wire)
    app.register("svc/s", "json", export=True)
    app.import_namespace("svc/s", "svc/s")
    app.start()
    far = ComposeIOBus("far", global_transport=Port(wire))
    far.start(announce_time=False)
    try:
        for _ in range(3):
            app.publish("svc/s", {"ok": True}, source="inside")
        assert len(wire.states("svc/s", "crossover")) == 3        # one per publish, no echo
        n = len(wire.log)
        for _ in range(3):
            far.publish_state("svc/s", {"ok": False}, source="outside")
        assert len(wire.log) - n == 3                                # the far side's own three only
    finally:
        far.stop()
        app.stop()


def test_stop_removes_the_state_forwarders():
    wire = Wire()
    app = _app(wire)
    app.register("svc/s", "json", export=True)
    app.import_namespace("svc/in", "local/in")
    before = (len(app.internal_bus._on_message_callbacks),
              len(app.external_bus._on_message_callbacks))
    app.start()
    during = (len(app.internal_bus._on_message_callbacks),
              len(app.external_bus._on_message_callbacks))
    assert during > before                                       # the instrument can see them
    app.stop()
    assert (len(app.internal_bus._on_message_callbacks),
            len(app.external_bus._on_message_callbacks)) == before


def test_the_forwarded_source_is_the_loop_guard_tag_and_hides_the_real_publisher():
    """KNOWN LIMIT, pinned so nobody mistakes it for a feature: the forwarded message carries
    source "crossover" (the APP-C7 loop guard), so the far bus attributes the namespace to a node
    called "crossover" that sends no heartbeat.  Keeping the real source needs the kernel envelope
    field `via` (open item in [CXC-FRESH-CONNECTOR-RECEIPT]); nothing of it is built."""
    wire = Wire()
    app = _app(wire)
    app.register("svc/s", "json", export=True)
    app.start()
    far = ComposeIOBus("far", global_transport=Port(wire))
    far.start(announce_time=False)
    try:
        app.publish("svc/s", {"ok": True}, source="the-real-node")
        assert far._ns_publisher.get("svc/s") == "crossover"
        assert {m.source for m in wire.states("svc/s")} == {"crossover"}
    finally:
        far.stop()
        app.stop()


def test_the_loop_guard_set_is_taken_and_released_under_a_lock():
    """Two threads asking to forward the same name at the same instant: exactly one gets in.

    The guard set is shared by every thread.  A bare `if key in set: ... set.add(key)` lets two
    threads both pass the check.  The set below is slowed at the check so that an unlocked
    check-then-add loses this race every time."""
    import time

    class SlowSet(set):
        def __contains__(self, item):
            hit = super().__contains__(item)
            time.sleep(0.02)
            return hit

    app = ComposeApp("lock-test")
    app._crossover_active = SlowSet()
    barrier = threading.Barrier(6)
    got: list[bool] = []

    def worker():
        barrier.wait(5)
        got.append(app._crossover_enter("svc/s"))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert sorted(got) == [False] * 5 + [True], got
    app._crossover_leave("svc/s")
    assert "svc/s" not in app._crossover_active
    assert app._crossover_enter("svc/s") is True                  # released: it can be taken again
    app._crossover_leave("svc/s")


@pytest.mark.parametrize("kind", ["export", "route"])
def test_every_forward_goes_through_the_guard_helper(kind):
    """`_forward` must take the loop guard via `_crossover_enter`, never an inline check.

    The lock test above pins the helper; this one pins its USE.  An inlined
    `if key in set: return; set.add(key)` in `_forward` would leave the lock test green and
    reintroduce the check-then-add race, so count the helper's calls during one forward."""
    wire = Wire()
    app = _app(wire)
    if kind == "export":
        app.register("svc/s", "json", export=True)
        internal = "svc/s"
    else:
        app.register("_app/s", "json")
        app.route_external("_app/s", "svc/s")
        internal = "_app/s"
    taken: list[str] = []
    real_enter = app._crossover_enter

    def counting_enter(key):
        taken.append(key)
        return real_enter(key)

    app._crossover_enter = counting_enter
    app.start()
    try:
        app.publish(internal, {"ok": True}, source="healthy-emitter")
        assert len(wire.states("svc/s", source="crossover")) == 1       # it did cross
        assert taken == ["svc/s"], (
            f"{kind}: one forward must take the guard once through _crossover_enter, "
            f"saw {taken}")
    finally:
        app.stop()


def test_a_forward_on_one_thread_holds_the_guard_for_that_name_only():
    """The guard is per NAME: a forward in flight on `svc/a` never stops `svc/b`."""
    wire = Wire()
    app = _app(wire)
    app.register("svc/a", "json", export=True)
    app.register("svc/b", "json", export=True)
    app.start()
    inside, release, done = threading.Event(), threading.Event(), threading.Event()
    real = app.external_bus.publish_state

    def slow(ns, value, source=""):
        if ns == "svc/a":
            inside.set()
            assert release.wait(5)
        return real(ns, value, source=source)

    app.external_bus.publish_state = slow
    try:
        a = threading.Thread(target=lambda: app.publish("svc/a", {"n": 1}, source="a"))
        a.start()
        assert inside.wait(5)
        b = threading.Thread(target=lambda: (app.publish("svc/b", {"n": 2}, source="b"),
                                             done.set()))
        b.start()
        assert done.wait(5)
        assert [m.value for m in wire.states("svc/b")] == [{"n": 2}]
        release.set()
        a.join(5)
        b.join(5)
    finally:
        release.set()
        app.stop()
