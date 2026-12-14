"""ComposeApp crossover on real topologies: imports hear the transport, every cycle is bounded.

Two faults a one-thread, no-subscribe test double cannot show ([APP-ARCH-CROSSOVER],
[CXC-FRESH-CONNECTOR-RECEIPT]):

* IMPORTS ARE DEAF unless the transport is told to subscribe to the imported name, in whichever
  order `connect()` and `start()` happen (`from_config` connects BEFORE `start()`).  The double
  here delivers only what a port subscribed to, as MQTT does.
* A DECLARED CYCLE (A exports X as P, B imports P as Q and exports Q as R, A imports R as X) must
  END, now that every repeat crosses and a change-only echo no longer ends it.  The guard is main's:
  a forwarded message carries source "crossover", and an EXPORT never forwards a message whose source
  is "crossover" (it came in through an import).  No identity record, no per-thread state.

Every topology of the two reviews runs on an in-process hub (synchronous; one delivery thread per
port; with echo to the sender) AND on a real localhost mosquitto.  Every delivery count is asserted
EXACTLY, and a send cap turns a runaway cycle into a failure, not a hang.  Never a LAN broker.

WHAT THE COUNTS PIN, SO A READER KNOWS THE PRICE: an app that imports a name and exports the same
internal name (a RELAY) forwards nothing onward, because what it imports carries source "crossover".
That is the guard doing its job, and the cost the spec names; the kernel `via` field (open item)
would remove it.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time

import pytest

from composebus.transport import BusMessage, MessageType, Transport
from composeio.app import CROSSOVER_SOURCE, ComposeApp

CAP = 400            # sends, over all buses of one test, before a cycle is declared runaway
BURST_CAP_PER_PUBLISH = 12
HUBS = ["hub_sync", "hub_thr", "hub_thr_echo"]
MODES = HUBS + ["mqtt"]
_HAVE_MOSQUITTO = shutil.which("mosquitto") is not None


@pytest.fixture(autouse=True)
def _quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


# --------------------------------------------------------------------------- #
# the media
# --------------------------------------------------------------------------- #
class Hub:
    """An in-process medium that, like a broker, hands a port only the names it subscribed to."""

    def __init__(self, threaded: bool, echo: bool) -> None:
        self.ports: list["Port"] = []
        self.threaded, self.echo = threaded, echo
        self.inflight = 0
        self.lock = threading.Lock()

    def publish(self, frm: "Port", msg: BusMessage) -> None:
        wire = json.dumps(msg.to_json())
        for p in list(self.ports):
            if p is frm and not self.echo:
                continue
            if msg.namespace in p.subs and p.up:
                p.deliver(wire)

    def settle(self, quiet: float = 0.4, timeout: float = 15.0) -> None:
        t0, calm_since = time.monotonic(), None
        while time.monotonic() - t0 < timeout:
            if self.inflight == 0:
                calm_since = calm_since or time.monotonic()
                if time.monotonic() - calm_since >= quiet:
                    return
            else:
                calm_since = None
            time.sleep(0.02)


class Port(Transport):
    def __init__(self, hub: Hub) -> None:
        self.hub, self.subs, self.alls = hub, set(), []
        self.up = False
        self.q: collections.deque[str] = collections.deque()
        self.th: threading.Thread | None = None
        self.subscribed_calls: list[str] = []
        hub.ports.append(self)

    def subscribe(self, ns, cb):
        self.subs.add(ns)
        self.subscribed_calls.append(ns)

    def subscribe_pattern(self, p): pass
    def unsubscribe(self, ns, cb): pass
    def subscribe_all(self, cb): self.alls.append(cb)
    def declare_refresh_intervals(self, i): pass

    def deliver(self, wire: str) -> None:
        if not self.hub.threaded:
            return self._dispatch(wire)
        with self.hub.lock:
            self.hub.inflight += 1
        self.q.append(wire)

    def _dispatch(self, wire: str) -> None:
        m = BusMessage.from_json(json.loads(wire))
        for cb in list(self.alls):
            cb(m)

    def _run(self) -> None:
        while self.up:
            if self.q:
                wire = self.q.popleft()
                try:
                    self._dispatch(wire)
                finally:
                    with self.hub.lock:
                        self.hub.inflight -= 1
            else:
                time.sleep(0.002)

    def send(self, m): self.hub.publish(self, m)

    def start(self):
        self.up = True
        if self.hub.threaded and self.th is None:
            self.th = threading.Thread(target=self._run, daemon=True)
            self.th.start()

    def stop(self): self.up = False

    @property
    def is_connected(self): return self.up


@pytest.fixture(scope="module")
def broker(tmp_path_factory):
    """A throwaway mosquitto on 127.0.0.1 only; stopped by its own pid at the end."""
    if not _HAVE_MOSQUITTO:
        pytest.skip("no `mosquitto` on PATH: the real-broker rows were NOT run")
    work = tmp_path_factory.mktemp("mosq")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    conf = work / "m.conf"
    conf.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\npersistence false\n"
                    # a receiver must not lose messages to the broker's default
                    # queue limit (1000) when a burst is faster than it reads:
                    # that would be the test's loss, not the code's
                    f"max_queued_messages 0\n")
    proc = subprocess.Popen(["mosquitto", "-c", str(conf)], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("the localhost test broker did not come up")
        yield port
    finally:
        proc.terminate()
        proc.wait(10)


# --------------------------------------------------------------------------- #
# a world: apps on one medium, deliveries counted at each app's INTERNAL bus
# --------------------------------------------------------------------------- #
class World:
    def __init__(self, mode: str, request: pytest.FixtureRequest) -> None:
        self.mode, self.apps = mode, {}
        self.hub = Hub("thr" in mode, "echo" in mode) if mode in HUBS else None
        self.port = request.getfixturevalue("broker") if mode == "mqtt" else None
        self.sent = 0
        self.cap = CAP
        self.runaway = False
        self.counts: collections.Counter = collections.Counter()
        self.prefix = f"t{os.getpid()}x{id(self) % 100000}"
        self.lock = threading.Lock()
        self.ports: dict[str, Port] = {}

    def n(self, name: str) -> str:
        return f"{self.prefix}/{name}"

    def app(self, name: str, *, exports=(), imports=()) -> ComposeApp:
        a = ComposeApp(f"{self.prefix}-{name}")
        for src, ext in exports:
            a.export(self.n(src), self.n(ext))
        for ext, dst in imports:
            a.import_namespace(self.n(ext), self.n(dst))
        self.apps[name] = a
        self._cap(a.internal_bus)
        self._cap(a.external_bus)
        a.internal_bus.on_message(lambda m, k=name: self._count(k, m))
        return a

    def _cap(self, bus) -> None:
        orig = bus._send_message

        def capped(m):
            if not m.namespace.startswith(self.prefix):      # clock, heartbeat, discovery: not ours
                orig(m)
                return
            with self.lock:
                if self.sent >= self.cap:
                    self.runaway = True
                    return
                self.sent += 1
            orig(m)
        bus._send_message = capped

    def _count(self, app_name: str, m: BusMessage) -> None:
        if m.type in (MessageType.STATE, MessageType.EVENT) and m.namespace.startswith(self.prefix):
            with self.lock:
                self.counts[(app_name, m.namespace[len(self.prefix) + 1:], m.type.name)] += 1

    def connect(self, a: ComposeApp, name: str) -> None:
        if self.hub is not None:
            port = Port(self.hub)
            self.ports[name] = port
            a.connect_transport_instance("hub", port)
        else:
            a.connect_transport("mqtt", broker="127.0.0.1", port=self.port,
                                client_id=f"{a._app_id}-{os.getpid()}")

    def run(self, before_start: bool = True) -> None:
        if before_start:
            for name, a in self.apps.items():
                self.connect(a, name)
        for a in self.apps.values():
            a.start()
        if not before_start:
            for name, a in self.apps.items():
                self.connect(a, name)
        self.settle(1.0 if self.mode == "mqtt" else 0.0)
        self.counts.clear()

    def settle(self, extra: float = 0.0) -> None:
        if self.hub is not None:
            self.hub.settle()
            return
        # a broker has no in-flight counter: wait until nothing was sent for a while
        t0, last, calm = time.monotonic(), -1, None
        while time.monotonic() - t0 < 30:
            if self.sent == last:
                calm = calm or time.monotonic()
                if time.monotonic() - calm >= (extra or 1.2):
                    return
            else:
                last, calm = self.sent, None
            time.sleep(0.05)

    def publish(self, app: str, ns: str, value="on") -> None:
        self.apps[app].publish(self.n(ns), value)
        self.settle(1.2)

    def got(self, app: str, ns: str, kind: str = "STATE") -> int:
        return self.counts[(app, ns, kind)]

    def stop(self) -> None:
        for a in self.apps.values():
            try:
                a.stop()
            except Exception:
                pass


@pytest.fixture
def world(request):
    made: list[World] = []

    def make(mode: str) -> World:
        w = World(mode, request)
        made.append(w)
        return w
    yield make
    for w in made:
        w.stop()


def _no_runaway(w: World) -> None:
    assert not w.runaway, f"a cycle did not end: {w.sent} sends hit the cap of {w.cap}"


# --------------------------------------------------------------------------- #
# P0: imports hear the transport, whatever the order of connect() and start()
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("before_start", [True, False], ids=["connect-then-start", "start-then-connect"])
def test_an_import_hears_a_subscribe_aware_transport_in_either_order(world, mode, before_start):
    w = world(mode)
    w.app("pub", exports=[("X", "X")])
    w.app("sub", imports=[("X", "Y")])
    w.run(before_start)
    w.publish("pub", "X")
    assert w.got("sub", "Y") == 1, (
        f"{mode}, {'before' if before_start else 'after'} start: the importer got "
        f"{w.got('sub', 'Y')} of 1 (an import must subscribe the transport itself)")
    w.publish("pub", "X")                                   # a repeat crosses too
    assert w.got("sub", "Y") == 2


@pytest.mark.parametrize("mode", MODES)
def test_an_imported_event_hears_the_transport_before_start(world, mode):
    w = world(mode)
    w.app("pub", exports=[("X", "X")])
    w.app("sub", imports=[("X", "Y")])
    w.run(True)
    w.apps["pub"].publish_event(w.n("X"), "ping", {"a": 1})
    w.settle(1.2)
    assert w.got("sub", "Y", "EVENT") == 1


@pytest.mark.parametrize("mode", HUBS)
def test_the_importing_app_asks_each_transport_to_subscribe_the_imported_name(world, mode):
    w = world(mode)
    w.app("sub", imports=[("X", "Y")])
    w.run(True)
    assert w.n("X") in w.ports["sub"].subscribed_calls


def test_from_config_imports_hear_the_broker(world, tmp_path):
    """`from_config` connects the transport BEFORE start(): the order the review found deaf."""
    w = world("mqtt")
    pub = w.app("pub", exports=[("X", "X")])
    cfg = tmp_path / "c.compose.yaml"
    cfg.write_text(
        "app:\n  id: cfg-importer\n"
        "namespaces:\n"
        f"  - name: {w.n('Y')}\n    state_engine: binary\n    import: true\n    import_from: {w.n('X')}\n")
    sub = ComposeApp.from_config(str(cfg), app_id=f"{w.prefix}-cfg", transport="mqtt",
                                 broker="127.0.0.1", port=w.port,
                                 client_id=f"{w.prefix}-cfg-{os.getpid()}")
    w.apps["sub"] = sub
    sub.internal_bus.on_message(lambda m: w._count("sub", m))
    w.connect(pub, "pub")
    pub.start()
    sub.start()
    w.settle(1.5)
    w.counts.clear()
    w.publish("pub", "X")
    assert w.got("sub", "Y") == 1


# --------------------------------------------------------------------------- #
# P1: the topologies, exact counts.  (app, internal name) -> deliveries per publish
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mode", MODES)
def test_one_app_exporting_and_importing_one_name_delivers_once(world, mode):
    w = world(mode)
    w.app("A", exports=[("X", "X")], imports=[("X", "X")])
    w.run()
    w.publish("A", "X")
    assert w.got("A", "X") == 1
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_two_apps_with_the_same_names_deliver_once_each(world, mode):
    w = world(mode)
    for n in ("A", "B"):
        w.app(n, exports=[("X", "X")], imports=[("X", "X")])
    w.run()
    w.publish("A", "X")
    assert (w.got("A", "X"), w.got("B", "X")) == (1, 1)
    w.publish("A", "X")                                     # a repeat: two crossings, no echo
    assert (w.got("A", "X"), w.got("B", "X")) == (2, 2)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_chain_through_distinct_names_stops_at_the_relaying_app(world, mode):
    w = world(mode)
    w.app("A", exports=[("X", "P")])
    w.app("B", imports=[("P", "Q")], exports=[("Q", "R")])
    w.app("C", imports=[("R", "Z")])
    w.run()
    w.publish("A", "X")
    # the middle app imports P as Q and exports Q: what it imports is source "crossover", so the
    # export stands down.  One hop, by design (the relay limit named in the module docstring).
    assert (w.got("A", "X"), w.got("B", "Q"), w.got("C", "Z")) == (1, 1, 0)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_chain_where_the_middle_app_relays_the_same_name_tells_the_end_once(world, mode):
    w = world(mode)
    w.app("A", exports=[("X", "X")])
    w.app("B", imports=[("X", "X")], exports=[("X", "X")])
    w.app("C", imports=[("X", "X")])
    w.run()
    w.publish("A", "X")
    # C hears A's export itself (one external name, one medium); B's export of what it imported
    # stands down, so C is not told twice.
    assert (w.got("A", "X"), w.got("B", "X"), w.got("C", "X")) == (1, 1, 1)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_declared_ring_through_different_names_ends_at_the_first_relay(world, mode):
    """A.X -> P -> B.Q -> R -> A.X.  The lap would come back on another thread with another name;
    B's export of what it imported (source "crossover") never leaves, so it never does."""
    w = world(mode)
    w.app("A", exports=[("X", "P")], imports=[("R", "X")])
    w.app("B", imports=[("P", "Q")], exports=[("Q", "R")])
    w.run()
    w.publish("A", "X")
    assert (w.got("A", "X"), w.got("B", "Q")) == (1, 1)
    _no_runaway(w)
    w.publish("A", "X")                                     # a repeat crosses too, and ends the same way
    assert (w.got("A", "X"), w.got("B", "Q")) == (2, 2)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_three_app_ring_ends_at_the_first_relay(world, mode):
    w = world(mode)
    w.app("A", exports=[("X", "P")], imports=[("T", "X")])
    w.app("B", imports=[("P", "Q")], exports=[("Q", "R")])
    w.app("C", imports=[("R", "S")], exports=[("S", "T")])
    w.run()
    w.publish("A", "X")
    assert (w.got("A", "X"), w.got("B", "Q"), w.got("C", "S")) == (1, 1, 0)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_ring_through_the_same_name_in_two_apps_ends(world, mode):
    w = world(mode)
    w.app("A", exports=[("X", "X")], imports=[("X", "X")])
    w.app("B", imports=[("X", "X")], exports=[("X", "X")])
    w.run()
    w.publish("A", "X")
    assert (w.got("A", "X"), w.got("B", "X")) == (1, 1)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_cycle_inside_one_app_through_two_names_ends(world, mode):
    w = world(mode)
    w.app("A", exports=[("X", "P"), ("Y", "Q")], imports=[("P", "Y"), ("Q", "X")])
    w.run()
    w.publish("A", "X")
    # the export of P holds the guard for P while it forwards, so the import of P stands down:
    # the app never hears its own message back (as on main).
    assert (w.got("A", "X"), w.got("A", "Y")) == (1, 0)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_the_far_end_of_a_burst_is_the_last_value(world, mode):
    """30 on/off pairs through a ring: every app ends on `off` (no stale echo wins)."""
    w = world(mode)
    w.app("A", exports=[("X", "P")], imports=[("R", "X")])
    w.app("B", imports=[("P", "Q")], exports=[("Q", "R")])
    w.run()
    for _ in range(30):
        w.apps["A"].publish(w.n("X"), "on")
        w.apps["A"].publish(w.n("X"), "off")
    w.settle(1.5)
    assert w.apps["A"].get_state(w.n("X")) == "off"
    assert w.apps["B"].get_state(w.n("Q")) == "off"
    _no_runaway(w)


def _force_pair(w, app: str, source: str, ns: str, seq: int):
    """Make the next publish of `ns` by `source` on `app` carry `seq` on BOTH legs of its
    crossing: the internal bus's (source, ns) counter and the external bus's
    (crossover, ns) counter (the export republishes as "crossover"). composebus 0.1.6
    numbers each (source, namespace) on its own counter, so this, not the old bus-wide
    `_sequence`, is what repeats a (source, seq) pair ([REQ-SEQ-FIELD-AT-BRIDGE]). Returns a
    check that both legs took the number."""
    a = w.apps[app]
    legs = [(a.internal_bus, (source, w.n(ns))), (a.external_bus, (CROSSOVER_SOURCE, w.n(ns)))]
    for bus, key in legs:
        bus._seq_counters[key] = seq - 1

    def took() -> bool:
        return all(bus._seq_counters.get(key) == seq for bus, key in legs)
    return took


# --------------------------------------------------------------------------- #
# the review's own scripts, as tests: the seq-0 ring, the burst, a restart
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("seq", [(1 << 32) - 1, 0], ids=["clock-wraps", "unnumbered-from-the-start"])
def test_a_ring_message_numbered_zero_still_ends(world, mode, seq):
    """The review's seq-0 ring: a bridge that does not number its frames sends 0, and an identity guard
    had no identity for them; this guard never looked at the number.  The kernel itself no longer
    emits 0 ([REQ-SEQ-FIELD-AT-BRIDGE]: its (source, namespace) counter goes from 2^32-1 to 1), so both
    cases now check that a publish at the counter's wrap, and one at its start, crosses once and
    the ring ends."""
    w = world(mode)
    w.app("A", exports=[("X", "P")], imports=[("R", "X")])
    w.app("B", imports=[("P", "Q")], exports=[("Q", "R")])
    w.run()
    bus, key = w.apps["A"].internal_bus, (w.apps["A"]._app_id, w.n("X"))
    bus._seq_counters[key] = seq                     # composebus 0.1.6: one counter per (source, namespace)
    w.publish("A", "X")
    # The publish took the next number. The kernel never emits 0 ([REQ-SEQ-FIELD-AT-BRIDGE]): after
    # 2^32-1 the counter goes to 1, so a kernel-numbered message is never 0 and the "0" this
    # test once forced through the counter now reaches the guard only from a bridge that does
    # not number its frames, which this guard never looks at either.
    assert bus._seq_counters[key] == (seq + 1 if seq + 1 < (1 << 32) else 1)
    assert (w.got("A", "X"), w.got("B", "Q")) == (1, 1)
    _no_runaway(w)


@pytest.mark.parametrize("mode,n", [("hub_sync", 1300), ("hub_thr", 1300), ("mqtt", 1100)])
def test_a_burst_beyond_any_record_through_a_ring_ends(world, mode, n):
    """The review's burst: about 1100 distinct messages in flight turned a bounded record into a
    storm.  This guard keeps no record, so the size of a burst cannot matter: every publish
    crosses once and ends at the first relay."""
    w = world(mode)
    w.cap = n * BURST_CAP_PER_PUBLISH
    w.app("A", exports=[("X", "P")], imports=[("R", "X")])
    w.app("B", imports=[("P", "Q")], exports=[("Q", "R")])
    w.run()
    for _ in range(n):
        w.apps["A"].publish(w.n("X"), "on")
    w.settle(2.0)
    assert (w.got("A", "X"), w.got("B", "Q")) == (n, n)
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_a_publisher_that_restarts_is_never_swallowed(world, mode):
    """The review's restart: a restarted publisher counts its sequence from 1 again and an
    identity guard swallowed its fresh state.  Here a repeated (source, sequence) pair is just
    another message: it crosses every time."""
    w = world(mode)
    w.app("pub", exports=[("X", "X")])
    w.app("sub", imports=[("X", "Y")])
    w.run()
    for _ in range(3):
        took = _force_pair(w, "pub", w.apps["pub"]._app_id, "X", 41)   # the "restarted" counter
        w.publish("pub", "X")
        assert took(), "the publish did not carry the repeated (source, 41) pair"
    assert w.got("sub", "Y") == 3
    _no_runaway(w)


@pytest.mark.parametrize("mode", MODES)
def test_two_publishers_with_one_source_name_both_cross(world, mode):
    """The review's collision: two publishers with one source name and one sequence."""
    w = world(mode)
    w.app("A", exports=[("X", "X")])
    w.app("B", exports=[("X", "X")])
    w.app("C", imports=[("X", "Y")])
    w.run()
    for name in ("A", "B"):
        took = _force_pair(w, name, "sensor", "X", 7)      # both send (sensor, X, 7), and both cross as 7
        w.apps[name].publish(w.n("X"), "on", source="sensor")
        assert took()
        w.settle(1.2)
    assert w.got("C", "Y") == 2


def test_a_retained_replay_at_subscribe_does_not_hide_a_fresh_message(world):
    """The review's retained replay: the old (source, sequence) pair arrives at the receiver's own
    subscribe, then the publisher restarts and sends the same pair.  Both reach the importer."""
    w = world("mqtt")
    w.app("pub", exports=[("X", "X")])
    w.run()
    took = _force_pair(w, "pub", w.apps["pub"]._app_id, "X", 9)   # v1 goes out as seq 9
    w.apps["pub"].publish(w.n("X"), "v1")
    assert took()
    w.settle(1.2)
    w.app("sub", imports=[("X", "Y")])
    w.connect(w.apps["sub"], "sub")
    w.apps["sub"].start()
    w.settle(1.5)
    replayed = w.got("sub", "Y")                         # a retained v1 may or may not be replayed: the broker decides
    took = _force_pair(w, "pub", w.apps["pub"]._app_id, "X", 9)   # the restarted publisher: v2 is seq 9 too
    w.apps["pub"].publish(w.n("X"), "v2")
    assert took()
    w.settle(1.2)
    assert w.got("sub", "Y") == replayed + 1
    assert w.apps["sub"].get_state(w.n("Y")) == "v2"


# --------------------------------------------------------------------------- #
# the message is what main sent, and what the guard reads
# --------------------------------------------------------------------------- #
def _watching_port(hub: Hub, ns: str) -> tuple[Port, list[BusMessage]]:
    port, seen = Port(hub), []
    port.subs.add(ns)
    port.up = True
    port.alls.append(seen.append)
    return port, seen


def test_a_forward_carries_source_crossover_and_the_publishers_value_and_data():
    hub = Hub(False, False)
    app = ComposeApp("tag")
    app.export("n/x", "n/x")
    app.connect_transport_instance("hub", Port(hub))
    _far, seen = _watching_port(hub, "n/x")
    app.start()
    try:
        app.internal_bus.publish_state("n/x", "on", source="the-real-node")
        app.internal_bus.publish_event("n/x", "ping", {"a": 1}, source="the-real-node")
        assert [(m.type, m.source) for m in seen] == [
            (MessageType.STATE, "crossover"), (MessageType.EVENT, "crossover")]
        assert seen[0].value == "on"
        assert (seen[1].event_type, seen[1].data) == ("ping", {"a": 1})
    finally:
        app.stop()


def test_an_export_does_not_forward_a_message_that_an_import_brought_in():
    """The guard (APP-C7), read at the message: source "crossover" on the internal bus is a
    message that came in through an import, so the export of the same name stands down."""
    hub = Hub(False, False)
    app = ComposeApp("guard")
    app.export("n/x", "n/out")
    app.connect_transport_instance("hub", Port(hub))
    _far, seen = _watching_port(hub, "n/out")
    app.start()
    try:
        app.internal_bus.publish_state("n/x", "on", source="crossover")
        assert seen == []
        app.internal_bus.publish_state("n/x", "on", source="anyone-else")
        assert len(seen) == 1
    finally:
        app.stop()


def test_a_message_with_no_source_or_no_sequence_is_forwarded_once_and_a_loop_ends():
    """Sequence 0 or no source (an old peer, CAN, UART) crosses like any other and the cycle
    that it closes ends: the guard has no use for either field."""
    hub = Hub(False, False)
    app = ComposeApp("anon")
    app.export("n/x", "n/p")
    app.import_namespace("n/p", "n/y")
    app.export("n/y", "n/q")
    app.import_namespace("n/q", "n/x")
    app.connect_transport_instance("hub", Port(hub))
    app.start()
    try:
        for source, seq in (("someone", 0), ("", 5), ("", 0)):
            before = len(app.internal_bus._message_log)
            app.external_bus.send_message(
                BusMessage("n/p", MessageType.STATE, value="on", source=source, sequence=seq))
            made = [m for m in app.internal_bus._message_log[before:] if m.namespace in ("n/y", "n/x")]
            assert [m.namespace for m in made] == ["n/y"], (source, seq, made)
    finally:
        app.stop()
