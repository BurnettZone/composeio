"""Change scenarios for the converted sources (adapted from independent QA probes).

[CXC-SOB-RETAINED-REASSERT-WITHIN-HORIZON]. Things the builder's
test_retained_reassert_sources.py does not exercise:
  * the value CHANGES (so a re-send must carry the newest value, not the first);
  * a change lands exactly when a re-send is due (re-send racing a real change);
  * the avatar's own real-time poll cadence is driven (the builder's idle hook never
    re-classifies, because `time.time` is not on the injected clock);
  * a bus with TWO global transports whose horizons differ (H = 90 and 30, and a
    declared cadence on one) -- every broker's copy must survive;
  * the scoped (`namespace_by_id`) avatar namespace;
  * a second WRITER on the deliverable namespaces (deliverable_monitor, launched by
    start-console-daemons.sh) -- what the re-send does to the namespace.
Fakes: one fake broker PER transport, expiry honoured on one injected clock.
"""
from __future__ import annotations
import json, os, sys, types
import pytest
from . import _local_clock  # the shared fake-clock sleep patch: module-local, never the global time.sleep
from composeio import source_bus
from composeio.bus import ComposeIOBus
from composeio.transport_mqtt import MQTTTransport

TREE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PUB = os.path.join(TREE, "compose_projects", "intelligence", "publisher")
if _PUB not in sys.path:
    sys.path.insert(0, _PUB)
import deliverable_watcher      # noqa: E402
import transcript_publisher     # noqa: E402
import deliverable_monitor      # noqa: E402

P = "composeio/global/"


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


class Broker:
    def __init__(self, clock): self.clock, self.store, self.log = clock, {}, []
    def publish(self, topic, payload, retain, expiry):
        self.log.append((self.clock(), topic, payload, expiry))
        if retain:
            self.store[topic] = (payload, int(expiry), self.clock())
    def read(self, topic):
        g = self.store.get(topic)
        if g is None: return None
        payload, exp, at = g
        rem = exp - (self.clock() - at)
        return None if rem <= 0 else (payload, rem)
    def sends(self, topic): return [(t, json.loads(p)) for t, tp, p, _ in self.log if tp == topic]


class Client:
    def __init__(self, b): self.b = b
    def publish(self, topic, payload, qos=0, retain=False, properties=None):
        self.b.publish(topic, payload, retain, getattr(properties, "MessageExpiryInterval", None))
    def subscribe(self, *a, **k): pass
    def message_callback_add(self, *a): pass
    def loop_stop(self): pass
    def disconnect(self): pass


def _transport(clock, horizon, cid, cadences=None):
    b = Broker(clock)
    t = MQTTTransport(broker="test.invalid", client_id=cid, transport_id=f"mqtt-{cid}")  # composebus 0.1.6 REQ-TRANSPORT-ID: a transport_id is unique per bus.
    t.RETAIN_EXPIRY_DEFAULT_S = horizon            # instance: per-transport horizon
    if cadences:
        t.declare_refresh_intervals(cadences)
    t._client, t._connected = Client(b), True
    return t, b


def make_world(monkeypatch, tmp_path, horizons=(90,), cadences=None):
    clock = Clock()
    monkeypatch.setattr(source_bus, "_monotonic", clock, raising=False)
    monkeypatch.setenv("COMPOSEIO_LOCK_DIR", str(tmp_path))
    ts, bs = [], []
    for i, h in enumerate(horizons):
        t, b = _transport(clock, h, f"t{i}", (cadences or {}).get(i))
        ts.append(t); bs.append(b)
    bus = ComposeIOBus(bus_id="console", global_transport=ts[0])
    for t in ts[1:]:
        bus.attach_connector(t, "global")
    return types.SimpleNamespace(clock=clock, brokers=bs, bus=bus, tmp=tmp_path)


def gaps(times):
    return [b - a for a, b in zip(times, times[1:])]


# ------------------------------------------------------------------ avatar
AV = "self/avatar/expression"


def run_avatar(w, monkeypatch, *, seconds, script, probe=None, by_id=False):
    """script(now) -> expression name; the publisher's change gate sees it. Both
    `time.time` in the publisher and the helper's monotonic clock are the ONE clock."""
    monkeypatch.setattr(transcript_publisher.time, "time", w.clock)
    state = {"last": None}

    def avatar_event(self, now):
        e = script(now)
        if e == state["last"]:
            return None
        state["last"] = e
        return (AV, {"expression": e})
    monkeypatch.setattr(transcript_publisher.TranscriptPublisher, "avatar_event", avatar_event)

    def follow_lines(fh, poll_s=0.5, on_idle=None):
        for _ in range(seconds):
            w.clock.t += 1.0
            on_idle()
            if probe: probe(w.clock.t)
        return
        yield
    mod = types.ModuleType("tail_follow"); mod.follow_lines = follow_lines
    monkeypatch.setitem(sys.modules, "tail_follow", mod)
    jl = w.tmp / "t.jsonl"; jl.write_text("")
    assert transcript_publisher.run(str(jl), "qa", "", bus=w.bus, namespace_by_id=by_id) == 0


def _vals(sends):
    return [v["val"]["expression"] if "expression" in v["val"] else v["val"] for _, v in sends]


def test_avatar_resend_carries_the_NEWEST_expression_after_a_change(monkeypatch, tmp_path):
    w = make_world(monkeypatch, tmp_path)
    run_avatar(w, monkeypatch, seconds=200,
               script=lambda now: "focused" if now < 1012 else "grounded")
    s = w.brokers[0].sends(P + AV)
    v = _vals(s)
    assert v[0] == "focused" and "grounded" in v
    i = v.index("grounded")
    assert all(x == "grounded" for x in v[i:]), f"an old expression was re-sent after the change: {v}"
    assert len(v) - i >= 3, f"no renewals of the new value: {v}"
    assert all(g <= 30 + 1e-9 for g in gaps([t for t, _ in s])), gaps([t for t, _ in s])


def test_avatar_change_racing_a_due_resend(monkeypatch, tmp_path):
    """The real classification poll runs every 5 s from 1000; a re-send of 'focused'
    is due at elapsed >= 30 - 5 = 25, i.e. at 1025 -- exactly when the poll flips the
    expression. Wire must show the old value NEVER after the new one, the new value
    exactly once at 1025, and the retained copy must be the new value throughout."""
    w = make_world(monkeypatch, tmp_path)
    seen = []
    run_avatar(w, monkeypatch, seconds=300,
               script=lambda now: "focused" if now < 1025 else "grounded",
               probe=lambda now: seen.append((now, w.brokers[0].read(P + AV))))
    s = w.brokers[0].sends(P + AV)
    at1025 = [x for t, x in s if t == 1025.0]
    assert [x["val"]["expression"] for x in at1025] == ["grounded"], at1025
    v = _vals(s); i = v.index("grounded")
    assert v[:i] == ["focused"], v
    assert all(x == "grounded" for x in v[i:])
    assert all(r is not None for _, r in seen), "retained copy lapsed"
    for now, r in seen:
        if now >= 1025:
            assert json.loads(r[0])["val"]["expression"] == "grounded"


def test_avatar_two_transports_with_different_horizons(monkeypatch, tmp_path):
    w = make_world(monkeypatch, tmp_path, horizons=(90, 30))
    seen = []
    run_avatar(w, monkeypatch, seconds=3 * 90 + 2, script=lambda now: "focused",
               probe=lambda now: seen.append([b.read(P + AV) for b in w.brokers]))
    assert all(all(r is not None for r in row) for row in seen), \
        "a broker's copy lapsed: the shorter horizon was not honoured"
    for b in w.brokers:
        g = gaps([t for t, _ in b.sends(P + AV)])
        assert g and max(g) <= 10 + 1e-9, f"gap above min(H)/3 = 10: {g}"
        assert min(g) >= 10 - 2 * transcript_publisher.AVATAR_POLL_S - 1e-9, f"storm: {g}"


def test_avatar_scoped_namespace_with_a_declared_cadence_on_one_transport(monkeypatch, tmp_path):
    """namespace_by_id: the topic is self/qa/avatar/expression. Transport 1 declares a
    cadence of 8 s for it (H = 24), transport 0 does not (H = 90). The helper must ask
    for the SCOPED namespace, or it would read 90 and transport 1's copy would lapse."""
    scoped = "self/qa/avatar/expression"
    w = make_world(monkeypatch, tmp_path, horizons=(90, 90), cadences={1: {scoped: 8.0}})
    seen = []
    run_avatar(w, monkeypatch, seconds=120, script=lambda now: "focused", by_id=True,
               probe=lambda now: seen.append([b.read(P + scoped) for b in w.brokers]))
    assert w.brokers[1].sends(P + scoped), "nothing on the scoped topic"
    assert all(all(r is not None for r in row) for row in seen), "the scoped copy lapsed"


# ------------------------------------------------------------------ deliverable_watcher
MOD, NEW = "deliverable/modified", "deliverable/new"


def alert(name, change="modified"):
    return {"path": f"docs/{name}", "name": name, "node_id": name, "change": change}


def run_watcher(w, monkeypatch, *, cycles, script, interval=1.0, probe=None):
    """script(cycle_no) -> list of alerts for that cycle."""
    n = {"c": 0}

    def diff(prev, cur):
        n["c"] += 1
        return [dict(a) for a in script(n["c"])]
    monkeypatch.setattr(deliverable_watcher, "diff_snapshots", diff)
    monkeypatch.setattr(deliverable_watcher, "snapshot", lambda ledger: {})
    monkeypatch.setattr(deliverable_watcher.Ledger, "load", staticmethod(lambda p: None))

    def sleep(s):
        w.clock.t += s
        if probe: probe(w.clock.t)
    _local_clock.install(monkeypatch, deliverable_watcher, sleep)
    deliverable_watcher.run(str(w.tmp / "l.md"), "", interval, _loops=cycles,
                            persist=lambda *a: None, bus=w.bus)


def test_watcher_resend_carries_the_NEWEST_alert(monkeypatch, tmp_path):
    w = make_world(monkeypatch, tmp_path)
    run_watcher(w, monkeypatch, cycles=200,
                script=lambda c: [alert("a.md")] if c == 1 else [alert("b.md")] if c == 15 else [])
    v = [x["val"]["name"] for _, x in w.brokers[0].sends(P + MOD)]
    i = v.index("b.md")
    assert v[:i] == ["a.md"] and all(x == "b.md" for x in v[i:]) and len(v) - i >= 3, v


def test_watcher_change_racing_a_due_resend(monkeypatch, tmp_path):
    """a.md at cycle 1 (t=1001); its re-send is due at elapsed >= 29 -> cycle 30 (t=1030).
    b.md arrives IN cycle 30. Exactly one send at 1030 and it is b.md."""
    w = make_world(monkeypatch, tmp_path)
    run_watcher(w, monkeypatch, cycles=150,
                script=lambda c: [alert("a.md")] if c == 1 else [alert("b.md")] if c == 30 else [])
    s = w.brokers[0].sends(P + MOD)
    assert [x["val"]["name"] for t, x in s if t == 1030.0] == ["b.md"], s[:4]
    v = [x["val"]["name"] for _, x in s]
    assert v[0] == "a.md" and all(x == "b.md" for x in v[1:]), v


def test_watcher_two_namespaces_keep_independent_timers(monkeypatch, tmp_path):
    w = make_world(monkeypatch, tmp_path)
    run_watcher(w, monkeypatch, cycles=280,
                script=lambda c: [alert("a.md")] if c == 1 else [alert("n.md", "new")] if c == 17 else [])
    for ns in (MOD, NEW):
        g = gaps([t for t, _ in w.brokers[0].sends(P + ns)])
        assert g and max(g) <= 30 and min(g) >= 28, (ns, g)


def test_watcher_two_transports_with_different_horizons(monkeypatch, tmp_path):
    w = make_world(monkeypatch, tmp_path, horizons=(90, 30))
    seen = []
    run_watcher(w, monkeypatch, cycles=3 * 90 + 2, script=lambda c: [alert("a.md")] if c == 1 else [],
                probe=lambda now: seen.append([b.read(P + MOD) for b in w.brokers]))
    assert all(all(r is not None for r in row) for row in seen[1:]), "a broker's copy lapsed"
    for b in w.brokers:
        g = gaps([t for t, _ in b.sends(P + MOD)])
        assert max(g) <= 10 and min(g) >= 8, g


def _second_writer_world(monkeypatch, tmp_path, *, until=40):
    w = make_world(monkeypatch, tmp_path)
    changes = []
    w.bus.subscribe(MOD, lambda ns, new, old: changes.append((w.clock.t, (old or {}).get("name"),
                                                              (new or {}).get("name"))))

    def probe(now):
        if now == 1010.0:   # the agent edits y.md: the MONITOR publishes it
            deliverable_monitor._emit(w.bus, MOD, alert("y.md"))
    return w, changes, probe


def test_watcher_never_resends_over_another_writers_newer_alert(monkeypatch, tmp_path):
    """deliverable_monitor writes the SAME namespaces. Once it has written one since the
    watcher's last alert, the watcher's re-send must not put its older alert back."""
    w, changes, probe = _second_writer_world(monkeypatch, tmp_path)
    run_watcher(w, monkeypatch, cycles=100, script=lambda c: [alert("x.md")] if c == 1 else [],
                probe=probe)
    srcs = [(t, x["src"], x["val"]["name"]) for t, x in w.brokers[0].sends(P + MOD)]
    assert [s[1] for s in srcs] == ["deliverable-watcher", "deliverable-monitor"], srcs
    assert [c[2] for c in changes] == ["x.md", "y.md"], changes


def test_watcher_resumes_after_its_own_next_alert(monkeypatch, tmp_path):
    w, changes, probe = _second_writer_world(monkeypatch, tmp_path)
    run_watcher(w, monkeypatch, cycles=150,
                script=lambda c: [alert("x.md")] if c == 1 else [alert("z.md")] if c == 50 else [],
                probe=probe)
    s = w.brokers[0].sends(P + MOD)
    names = [(x["src"], x["val"]["name"]) for _, x in s]
    assert names[:3] == [("deliverable-watcher", "x.md"), ("deliverable-monitor", "y.md"),
                         ("deliverable-watcher", "z.md")], names
    assert all(n == ("deliverable-watcher", "z.md") for n in names[2:]) and len(names) >= 6, names


def test_the_guard_lives_in_the_shared_helper(monkeypatch, tmp_path):
    """Any source that names its `source` inherits it (the avatar later)."""
    w = make_world(monkeypatch, tmp_path)
    h = source_bus.RetainedReassert(w.bus, "g/ns", tick_s=1.0, source="me")
    h.send(lambda: w.bus.publish_state("g/ns", 1, source="me"))
    w.clock.t += 29
    assert h.due() is True
    w.bus.publish_state("g/ns", 2, source="other")
    assert h.superseded and h.due() is False
    h.send(lambda: w.bus.publish_state("g/ns", 3, source="me"))
    assert not h.superseded
    w.clock.t += 29
    assert h.due() is True


def test_the_guard_sees_another_writer_arriving_from_the_broker(monkeypatch, tmp_path):
    """Standalone: the other writer is in another process; its message arrives through
    the transport, which the helper subscribed for."""
    from composeio.transport import BusMessage, MessageType
    w = make_world(monkeypatch, tmp_path)
    t = w.bus._global_connectors[0]
    h = source_bus.RetainedReassert(w.bus, "g/ns", tick_s=1.0, source="me")
    assert "g/ns" in t._subscribers, "the helper did not subscribe the namespace"
    w.bus.start(announce_time=False) if False else None
    w.bus._wire_transport_incoming(t)
    h.send(lambda: w.bus.publish_state("g/ns", 1, source="me"))
    t._on_message(None, None, types.SimpleNamespace(
        topic=P + "g/ns", retain=False, properties=None,
        payload=json.dumps(BusMessage(namespace="g/ns", type=MessageType.STATE, value=9,
                                      source="elsewhere", scope="global").to_json()).encode()))
    assert h.superseded




# ------------------------------------------------------------------ busy transcript
def _run_busy(w, monkeypatch, idle):
    monkeypatch.setattr(transcript_publisher.time, "time", w.clock)
    monkeypatch.setattr(transcript_publisher.TranscriptPublisher, "avatar_event",
                        lambda self, now, _s={"d": False}: (None if _s["d"] else (_s.update(d=True) or (AV, {"expression": "focused"}))))
    seen = []

    def follow_lines(fh, poll_s=0.5, on_idle=None):
        for _ in range(3 * 90):
            w.clock.t += 1.0
            if idle:
                on_idle()
            seen.append(w.brokers[0].read(P + AV))
            yield json.dumps({"type": "user", "message": {"content": "x"}})
    mod = types.ModuleType("tail_follow"); mod.follow_lines = follow_lines
    monkeypatch.setitem(sys.modules, "tail_follow", mod)
    jl = w.tmp / "t.jsonl"; jl.write_text("")
    transcript_publisher.run(str(jl), "qa", "", bus=w.bus)
    return seen


@pytest.mark.parametrize("idle", [True, False], ids=["with-idle-control", "never-idle"])
def test_busy_transcript_keeps_the_avatar_retained(monkeypatch, tmp_path, idle):
    w = make_world(monkeypatch, tmp_path)
    seen = _run_busy(w, monkeypatch, idle)
    lapsed = [i for i, s in enumerate(seen) if s is None]
    assert not lapsed, f"retained avatar lapsed at t+{lapsed[0]+1}s of a busy transcript (H=90)"


# ------------------------------------------------------------------ failed publish keeps the age
def test_a_failed_publish_does_not_refresh_the_cached_entrys_age(monkeypatch, tmp_path):
    """A send that raised must leave the PREVIOUS entry's sent_at alone: refreshing it
    would make a replay carry a fuller expiry than the copy really has left."""
    from composeio.transport import BusMessage, MessageType
    w = make_world(monkeypatch, tmp_path)
    t = w.bus._global_connectors[0]
    import composeio.transport_mqtt as tm
    monkeypatch.setattr(tm, "_monotonic", w.clock)
    m = lambda v: BusMessage(namespace="g/x", type=MessageType.STATE, value=v, source="s", scope="global")
    t.send(m(1))
    w.clock.t += 50
    t._client.publish = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("refused"))
    # A transient failure of the first attempt queues the message and does not raise
    # ([CXC-SOB-HQ-R4-TRANSIENT]); the cached entry is still the previous one.
    try:
        t.send(m(2))
        assert t.health()["pending"] == 1
        entry = t._retained_cache[P + "g/x"]
        assert w.clock.t - entry["sent_at"] == 50, "a failed publish refreshed the entry's age"
    finally:
        t.stop()        # ends the retry of m(2), whose next attempt is set on this test's clock


# ------------------------------------------------------------------ same bus, same name; slow monitor
def test_samebus_a_second_publisher_with_the_same_source_name_is_another_writer(monkeypatch, tmp_path):
    """Adopted from QA's probe_r4 samebus row: on ONE bus another publisher writes the
    namespace with the same source NAME. Identity is the envelope of the helper's own
    publish window, never the name, so the watcher goes quiet and never re-sends x
    over z."""
    w = make_world(monkeypatch, tmp_path)

    def probe(now):
        if now == 1010.0:
            w.bus.publish_state(MOD, alert("z.md"), source="deliverable-watcher")
    run_watcher(w, monkeypatch, cycles=100, script=lambda c: [alert("x.md")] if c == 1 else [],
                probe=probe)
    names = [x["val"]["name"] for _, x in w.brokers[0].sends(P + MOD)]
    assert names == ["x.md", "z.md"], f"x was re-sent over z: {names}"


def test_window_a_slow_monitor_and_a_flood_never_silence_the_source_on_its_own_value(monkeypatch, tmp_path):
    """Adopted from QA's probe_r4 window row: a monitor registered BEFORE the helper
    takes long on the source's own message while another thread floods the bus with
    more than 16 messages. A log-window identity would lose the own message and
    silence the source; the own-publish window records it directly."""
    import threading, time as _t
    w = make_world(monkeypatch, tmp_path)
    seen = {"slow": False}
    flood_stop = threading.Event()

    def slow(msg):
        if getattr(msg, "namespace", None) == MOD and not seen["slow"]:
            seen["slow"] = True
            _t.sleep(0.3)
    w.bus.on_message(slow)

    def flood():
        i = 0
        while not flood_stop.is_set():
            w.bus.publish_state("qa/flood", i, source="flooder")
            i += 1
            _t.sleep(0.002)
    th = threading.Thread(target=flood, daemon=True)
    th.start()
    try:
        run_watcher(w, monkeypatch, cycles=100,
                    script=lambda c: [alert("x.md")] if c == 1 else [])
    finally:
        flood_stop.set()
        th.join(5)
    names = [x["val"]["name"] for _, x in w.brokers[0].sends(P + MOD)]
    assert len(names) >= 3 and set(names) == {"x.md"}, \
        f"the source silenced itself on its own value: {names}"


def test_g6_the_watcher_never_re_sends_a_stale_entry_after_a_same_bus_same_name_write(monkeypatch, tmp_path):
    """QA's g6 input: x; the monitor writes y (watcher quiet); a second publisher on the
    SAME bus writes z under the watcher's own name; the stale x must never come back."""
    w = make_world(monkeypatch, tmp_path)

    def probe(now):
        if now == 1010.0:
            deliverable_monitor._emit(w.bus, MOD, alert("y.md"))
        if now == 1020.0:
            w.bus.publish_state(MOD, alert("z.md"), source="deliverable-watcher")
    run_watcher(w, monkeypatch, cycles=100, script=lambda c: [alert("x.md")] if c == 1 else [],
                probe=probe)
    names = [x["val"]["name"] for _, x in w.brokers[0].sends(P + MOD)]
    assert names == ["x.md", "y.md", "z.md"], f"a stale value was re-sent: {names}"


def test_the_whole_slice_runs_on_composebus_0_1_2_the_base_checkouts_composebus(tmp_path):
    """The slice must pass with the composebus that is installed and pinned today
    (base 6312e4f5's `python/composebus`, byte-identical to PyPI 0.1.2): no composebus
    API is added. This test builds its OWN pristine copy (git archive of that commit's
    `python/composebus` into a temp dir), puts it first on PYTHONPATH in a subprocess,
    asserts which composebus was imported and that it has none of the methods this work
    once added, and runs the slice files there. It always runs: no environment
    variable and no skip."""
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    root = subprocess.run(["git", "-C", here, "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True, check=True).stdout.strip()
    base = tmp_path / "pristine"
    base.mkdir()
    arch = subprocess.run(["git", "-C", root, "archive", "6312e4f531604d788956484720b96b65906f22ce",
                           "python/composebus"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(base)], input=arch.stdout, check=True)
    cb = str(base / "python" / "composebus")
    assert os.path.isdir(os.path.join(cb, "composebus")), "the pristine composebus was not extracted"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([cb, os.environ.get("PYTHONPATH", "")]),
               PYTHONDONTWRITEBYTECODE="1", COMPOSEIO_LOCK_DIR=str(tmp_path / "locks"))
    (tmp_path / "locks").mkdir()
    probe = subprocess.run([sys.executable, "-c",
                            "import composebus; from composebus.bus import ComposeIOBus as B;"
                            "print(composebus.__file__, hasattr(B,'retain_horizon_s'),"
                            "hasattr(B,'was_emitted_here'))"],
                           env=env, capture_output=True, text=True)
    path, has_h, has_w = probe.stdout.split()
    assert path.startswith(cb), f"the pristine composebus was not first on the path: {path}"
    assert (has_h, has_w) == ("False", "False")
    r = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q",
                        f"--basetemp={tmp_path}/pt",
                        "test_retained_reassert.py", "test_retained_reassert_changes.py",
                        "test_retained_reassert_sources.py", "-k", "not whole_slice"],
                       env=env, capture_output=True, text=True, cwd=here)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-500:]
    assert "skipped" not in r.stdout.splitlines()[-1], r.stdout[-300:]
