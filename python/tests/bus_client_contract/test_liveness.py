"""Spec 109: heartbeat, liveness, verdicts.  Every case runs on a fake clock."""
from __future__ import annotations

import pytest

from . import surface
from ._rig import beat, health, state

NOT_BUILT = "spec 109 core not built"
NOT_ALIVE = "node_silent"


def _verdict(c, name):
    return surface.verdict_of(c, name)[0]


def _watch(c, name, suffix):
    """Every emission of the internal state `<name>/<suffix>`."""
    seen = []
    surface.internal_subscribe(c, f"{name}/{suffix}", lambda m: seen.append(surface.field(m, "val")))
    return seen


def _quiet_name(c, name, node):
    """A name of `node` whose own timeout is far off, so only its node can condemn it."""
    c.declare_node(name, node)
    c.declare_interval(name, 1000)
    c.subscribe(name, lambda m: None)


class Beater:
    """Beats of `node` every `every` s of fake time until `stop()`."""

    def __init__(self, transport, clock, node, every=5, first_seq=1):
        self.transport, self.clock, self.node, self.every = transport, clock, node, every
        self.seq = first_seq
        self.on = True
        self._tick()

    def _tick(self):
        if not self.on:
            return
        self.transport.deliver(beat(self.node, self.seq, self.every))
        self.seq += 1
        self.clock.call_later(self.every, self._tick)

    def stop(self):
        self.on = False


def run_heartbeat_publish(rig):
    for client_id, interval, expected in (("app-1", 5, [0, 5, 10, 15]),
                                          ("app-2", 2, list(range(0, 17, 2)))):
        c, t, k = rig.started(client_id, heartbeat_interval_s=interval)
        k.advance(16)
        beats = t.named(f"_device/{client_id}/heartbeat")
        assert [b.t for b in beats] == pytest.approx(expected)
        assert {(b.env["type"], b.retain, b.qos) for b in beats} == {("heartbeat", False, 0)}


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_heartbeat_publish(rig):
    run_heartbeat_publish(rig)


def run_heartbeat_body(rig):
    for client_id, interval in (("app-1", 5), ("app-2", 2)):
        c, t, k = rig.started(client_id, heartbeat_interval_s=interval)
        k.advance(6)
        bodies = [b.env["val"] for b in t.named(f"_device/{client_id}/heartbeat")]
        assert len(bodies) >= 2
        assert all(set(b) == {"node", "interval_s", "uptime_s"} for b in bodies), bodies
        assert {(b["node"], b["interval_s"]) for b in bodies} == {(client_id, interval)}
        uptimes = [b["uptime_s"] for b in bodies]
        assert uptimes == sorted(set(uptimes))


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_heartbeat_body(rig):
    run_heartbeat_body(rig)


def run_liveness_rule(rig):
    c, t, k = rig.client()
    _quiet_name(c, "lr/a", "n1")
    _quiet_name(c, "lr/c", "ctl")
    c.start()
    k.advance(0)
    Beater(t, k, "ctl")
    t.deliver(state("lr/a", 1, src="n1"))
    t.deliver(state("lr/c", 1, src="ctl"))
    for seq, at in ((1, 0), (2, 5), (3, 10)):
        k.advance_to(at)
        t.deliver(beat("n1", seq))
    k.advance_to(14)
    assert (_verdict(c, "lr/a"), _verdict(c, "lr/c")) == ("fresh", "fresh")
    k.advance_to(26)
    assert (_verdict(c, "lr/a"), _verdict(c, "lr/c")) == (NOT_ALIVE, "fresh")
    t.deliver(beat("n1", 99), retained=True, age_s=3 * 86400)
    k.advance(0)
    assert _verdict(c, "lr/a") == NOT_ALIVE

    late, lt, lk = rig.client("late-1")
    late.declare_node("lr/a", "n1")
    late.declare_interval("lr/a", 5)
    late.start()
    lk.advance(0)
    lt.deliver(beat("n1", 3), retained=True, age_s=3 * 86400)
    lk.advance(31)
    assert _verdict(late, "lr/a") == "never_received"


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_liveness_rule(rig):
    run_liveness_rule(rig)


def run_beat_sequence(rig):
    c, t, k = rig.client()
    _quiet_name(c, "bs/a", "n1")
    _quiet_name(c, "bs/c", "ctl")
    c.start()
    k.advance(0)
    Beater(t, k, "ctl")
    t.deliver(state("bs/a", 1, src="n1"))
    t.deliver(state("bs/c", 1, src="ctl"))
    for seq, at in ((10, 0), (11, 5), (12, 10)):
        k.advance_to(at)
        t.deliver(beat("n1", seq))
    k.advance_to(14)
    assert (_verdict(c, "bs/a"), _verdict(c, "bs/c")) == ("fresh", "fresh")
    k.advance_to(24)
    t.deliver(beat("n1", 12))
    k.advance_to(26)
    assert (_verdict(c, "bs/a"), _verdict(c, "bs/c")) == (NOT_ALIVE, "fresh")
    k.advance_to(27)
    t.deliver(beat("n1", 13))
    k.advance_to(28)
    assert (_verdict(c, "bs/a"), _verdict(c, "bs/c")) == ("fresh", "fresh")


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_liveness_beat_sequence(rig):
    run_beat_sequence(rig)


def run_death_notice(rig):
    c, t, k = rig.client()
    _quiet_name(c, "dn/a", "n1")
    c.start()
    k.advance(0)
    t.deliver(state("dn/a", 1, src="n1"))
    t.deliver(beat("n1", 1))
    k.advance(1)
    assert _verdict(c, "dn/a") == "fresh"
    t.deliver(health("n1", False))
    k.advance(0)
    assert _verdict(c, "dn/a") == NOT_ALIVE
    k.advance(1)
    t.deliver(beat("n1", 2))
    k.advance(0)
    assert _verdict(c, "dn/a") == NOT_ALIVE
    t.deliver(health("n1", True))
    t.deliver(beat("n1", 3))
    k.advance(0)
    assert _verdict(c, "dn/a") == "fresh"


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_death_notice(rig):
    run_death_notice(rig)


def run_unheard_node(rig):
    c, t, k = rig.client()
    names = ("valve/state", "door/state", "tank/state", "pump/state")
    c.declare_node("valve/state", "n1")
    alarms, fresh = {}, {}
    for name in names:
        c.declare_interval(name, 5)
        c.subscribe(name, lambda m: None)
        fresh[name] = _watch(c, name, "_fresh")
    c.start()
    k.advance(0)

    def count():
        return {n: fresh[n].count(0.0) for n in names}

    k.advance_to(3)
    t.deliver(state("tank/state", 1, src=""), retained=True, age_s=3 * 86400)
    t.deliver(state("pump/state", 1, src=""), retained=True, age_s=None)
    k.advance(0)
    assert surface.verdict_of(c, "tank/state") == ("stale", "source-silent")
    assert count()["tank/state"] == 1
    k.advance_to(20)
    for name in ("valve/state", "door/state", "pump/state"):
        assert surface.verdict_of(c, name) == ("not_yet_judged", "startup"), name
        assert fresh[name] and set(fresh[name]) == {1.0}, name
    k.advance_to(31)
    assert surface.verdict_of(c, "valve/state") == ("never_received", "never-heard")
    assert surface.verdict_of(c, "door/state") == ("never_received", "never-heard")
    assert surface.verdict_of(c, "pump/state") == ("stale", "source-silent")
    alarms = count()
    assert alarms == {n: 1 for n in names}
    k.advance_to(40)
    t.deliver(beat("n1", 1))
    k.advance_to(41)
    t.deliver(state("valve/state", 1, src="n1"))
    k.advance_to(42)
    assert _verdict(c, "valve/state") == "fresh"
    k.advance_to(56)
    assert _verdict(c, "valve/state") == NOT_ALIVE

    other, ot, ok = rig.client("watch-2")
    other.declare_node("hb/v", "n3")
    seen = _watch(other, "hb/v", "_verdict")
    other.start()
    ok.advance(3)
    Beater(ot, ok, "n3")
    ok.advance(60)
    assert seen and "never_received" not in seen


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_unheard_node(rig):
    run_unheard_node(rig)


def run_liveness_cause(rig):
    c, t, k = rig.client()
    _quiet_name(c, "cz/a", "n1")
    causes = _watch(c, "cz/a", "_cause")
    c.start()
    k.advance(0)
    assert causes == ["startup"]
    t.deliver(state("cz/a", 1, src="n1"))
    node = Beater(t, k, "n1")
    k.advance(1)
    # Of the causes on the way to `fresh`, only beat-resumed fits a first beat.
    assert causes[-1] == "beat-resumed"

    def step(fn, seconds=0):
        before = len(causes)
        fn()
        k.advance(seconds)
        return causes[before:]

    assert step(node.stop, 30) == ["source-silent"]
    back = {}
    assert step(lambda: back.update(n=Beater(t, k, "n1", first_seq=50)), 1) == ["beat-resumed"]
    back["n"].stop()
    assert step(lambda: t.deliver(health("n1", False))) == ["death-notice"]

    def revive():
        t.deliver(health("n1", True))
        t.deliver(beat("n1", 80))

    assert step(revive) == ["online"]
    live = Beater(t, k, "n1", first_seq=100)
    k.advance(1)

    def outage():
        live.stop()                 # nothing reaches a receiver whose link is down
        t.refuse_all = True
        t.set_link(False)

    down = step(outage, 30)

    def regain():
        t.refuse_all = False
        for _ in range(70):
            if t.up:
                break
            k.advance(0.5)
        assert t.up
        Beater(t, k, "n1", first_seq=200)

    up = step(regain, 1)
    assert down == ["link-down"] and up == ["link-up"], (down, up)
    assert not [s for s in t.sent if s.env["ns"].endswith(("/_cause", "/_fresh", "/_verdict"))]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_liveness_cause(rig):
    run_liveness_cause(rig)


def run_suspension(rig):
    c, t, k = rig.client()
    c.declare_node("su/a", "n1")
    c.declare_interval("su/a", 5)
    c.declare_node("su/b", "n2")
    got = []
    c.subscribe("su/a", lambda m: got.append(surface.field(m, "val")))
    c.subscribe("su/b", lambda m: None)
    causes, fresh = _watch(c, "su/a", "_cause"), _watch(c, "su/a", "_fresh")
    other = _watch(c, "su/b", "_verdict")
    c.start()
    k.advance(0)
    t.deliver(state("su/a", "v0", src="n1"))
    t.deliver(state("su/b", 1, src="n2"))
    node = Beater(t, k, "n1")
    Beater(t, k, "n2")
    assert _verdict(c, "su/a") == "fresh"
    c.suspend("n1", 1800)
    c.suspend("n2", 1800)
    marks = (len(causes), len(fresh))
    k.advance_to(100)
    node.stop()
    k.advance_to(150)
    t.deliver(state("su/a", "v150", src="n1"))
    k.advance(0)
    assert got[-1] == "v150"
    assert _verdict(c, "su/a") == "fresh"
    assert surface.suspended_until(c, "su/a") == pytest.approx(1800)
    assert "n1" in c.health()["suspended"]
    k.advance_to(1799)
    assert _verdict(c, "su/a") == "fresh" and (len(causes), len(fresh)) == marks
    changes_b = len(other)
    k.advance_to(1801)
    assert surface.verdict_of(c, "su/a") == ("stale", "source-silent")
    assert causes[marks[0]:] == ["source-silent"] and fresh[marks[1]:] == [0.0]
    assert _verdict(c, "su/b") == "fresh" and len(other) == changes_b
    assert surface.suspended_until(c, "su/a") is None
    assert not c.health().get("suspended")
    for duration in (None, 0):
        with pytest.raises((ValueError, TypeError)):
            c.suspend("n2", duration)
    assert surface.suspended_until(c, "su/b") is None


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_liveness_suspension(rig):
    run_suspension(rig)


def run_verdict_state(rig):
    c, t, k = rig.client()
    watched = {}
    for name in ("valve/state", "door/state"):
        c.declare_interval(name, 5)
        c.subscribe(name, lambda m: None)
        watched[name] = tuple(_watch(c, name, s) for s in ("_fresh", "_verdict", "_cause"))
    c.start()
    k.advance(0)
    for name in watched:
        assert watched[name] == ([1.0], ["not_yet_judged"], ["startup"]), name
    k.advance_to(16)
    t.deliver(state("valve/state", 1, src=""))
    k.advance(0)
    assert watched["valve/state"][0][-1] == 1.0 and watched["valve/state"][1][-1] == "fresh"
    k.advance_to(31)
    assert [w[-1] for w in watched["door/state"]] == [0.0, "never_received", "never-heard"]
    k.advance_to(32)
    assert [w[-1] for w in watched["valve/state"]] == [0.0, "stale", "source-silent"]
    k.advance_to(120)
    assert watched["door/state"][1] == ["not_yet_judged", "never_received"]
    assert watched["valve/state"][1] == ["not_yet_judged", "fresh", "stale"]
    assert not [s for s in t.sent if s.env["ns"].endswith(("/_fresh", "/_verdict", "/_cause"))]


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_verdict_state(rig):
    run_verdict_state(rig)


def run_verdict_set(rig):
    """Six of the seven texts.  `wire_unknown` is NOT driven: the spec gives no MQTT form for the
    value `unknown` (see the report)."""
    c, t, k = rig.client()
    for name in ("vs/fresh", "vs/stale", "vs/never", "vs/young"):
        c.declare_interval(name, 5)
    _quiet_name(c, "vs/silent", "n1")
    seen = {}
    for name in ("vs/fresh", "vs/stale", "vs/never", "vs/young", "vs/silent"):
        seen[name] = _watch(c, name, "_verdict")
    c.start()
    k.advance(0)
    assert seen["vs/young"] == ["not_yet_judged"]
    t.deliver(state("vs/stale", 1, src=""))
    t.deliver(state("vs/silent", 1, src="n1"))
    t.deliver(beat("n1", 1))
    k.advance_to(29)
    t.deliver(state("vs/fresh", 1, src=""))
    k.advance_to(31)
    assert {n: s[-1] for n, s in seen.items()} == {
        "vs/fresh": "fresh", "vs/stale": "stale", "vs/never": "never_received",
        "vs/young": "never_received", "vs/silent": "node_silent"}
    assert _verdict(c, "vs/undeclared") == "undeclared"

    link = {"ok": True}
    probe, pt, pk = rig.client("probe-1", link_probe=lambda: link["ok"])
    probe.declare_interval("vs/p", 5)
    verdicts, fresh = _watch(probe, "vs/p", "_verdict"), _watch(probe, "vs/p", "_fresh")
    probe.start()
    pk.advance(0)
    pt.deliver(state("vs/p", 1, src=""))
    link["ok"] = False
    pt.refuse_all = True
    pt.set_link(False)
    pk.advance(20)
    assert verdicts[-1] == "receiver_impaired" and fresh[-1] == 0.0


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_verdict_set(rig):
    run_verdict_set(rig)


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_staleness_timeout(rig):
    c, t, k = rig.client()
    c.declare_interval("st/slow", 5)
    c.declare_interval("st/fast", 0.01)
    c.start()
    k.advance(0)
    t.deliver(state("st/slow", 1, src=""))
    t.deliver(state("st/fast", 1, src=""))
    k.advance_to(0.10)
    assert _verdict(c, "st/fast") == "fresh"
    k.advance_to(0.12)
    assert _verdict(c, "st/fast") == "stale"
    k.advance_to(14.9)
    assert _verdict(c, "st/slow") == "fresh"
    k.advance_to(15.1)
    assert _verdict(c, "st/slow") == "stale"

    tick, tt, tk = rig.client("tick-1", tick_ms=250)
    tick.declare_interval("st/fast", 0.01)
    seen = _watch(tick, "st/fast", "_verdict")
    tick.start()
    tk.advance(0)
    tt.deliver(state("st/fast", 1, src=""))
    tk.advance(0.10)
    assert seen[-1] == "fresh"
    tk.advance(0.15)        # the first tick after 0.11 s is at 0.25 s
    assert seen[-1] == "stale"
    assert tick.health()["tick_ms"] == 250


def run_legacy_beat_read(rig):
    """The four pre-migration forms.  The last clause (a framed link, after the migration) is the
    CAN client's, which is not build-ready, and is not tested here."""
    c, t, k = rig.client()
    for node in ("old", "word", "new", "both"):
        _quiet_name(c, f"lg/{node}", node)
    c.start()
    k.advance(0)

    def old_form(node, seq):
        return {"ns": "_bus/heartbeat", "type": "heartbeat", "src": node, "scope": "global",
                "seq": seq, "val": {"node": node, "interval_s": 5, "uptime_s": seq}}

    def word_form(node, seq):
        return {"ns": f"_device/{node}/heartbeat", "type": "state", "val": seq, "src": node,
                "scope": "global", "seq": seq}

    for node in ("old", "word", "new", "both"):
        t.deliver(state(f"lg/{node}", 1, src=node))
    seq = 0
    for at in (0, 5, 10, 15, 20):
        k.advance_to(at)
        seq += 1
        t.deliver(old_form("old", seq))
        t.deliver(word_form("word", seq))
        t.deliver(beat("new", seq))
        t.deliver(beat("both", seq))
    k.advance_to(24)
    t.deliver(old_form("both", seq))        # the same seq on the second form: not a new beat
    k.advance_to(34)                        # 14 s after the last: within 3 x 5 s
    assert [_verdict(c, f"lg/{n}") for n in ("old", "word", "new")] == ["fresh"] * 3
    k.advance_to(36)                        # 16 s after the last, 12 s after the repeat
    assert [_verdict(c, f"lg/{n}") for n in ("old", "word", "new", "both")] == [NOT_ALIVE] * 4


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_legacy_beat_read(rig):
    run_legacy_beat_read(rig)


def run_name_node(rig):
    c, t, k = rig.client()
    c.declare_node("nn/first", "n1")
    c.declare_node("nn/fourth", "n1")
    for name in ("nn/first", "nn/second", "nn/third", "nn/fourth"):
        c.subscribe(name, lambda m: None)
    firsts, fourths = _watch(c, "nn/first", "_verdict"), _watch(c, "nn/fourth", "_verdict")
    second = _watch(c, "nn/second", "_verdict")
    c.start()
    k.advance(0)
    n1, n2 = Beater(t, k, "n1"), Beater(t, k, "n2")
    t.deliver(state("nn/first", 1, src="n1"))
    t.deliver(state("nn/third", 1, src="n2"))
    t.deliver(state("nn/fourth", 1, src="n1"))
    k.advance(40)
    assert [_verdict(c, n) for n in ("nn/first", "nn/third", "nn/fourth")] == ["fresh"] * 3
    n1.stop()
    k.advance(30)
    assert _verdict(c, "nn/first") == _verdict(c, "nn/fourth") == NOT_ALIVE
    assert firsts[-1] == fourths[-1] == NOT_ALIVE
    assert _verdict(c, "nn/third") == "fresh"
    n2.stop()
    k.advance(30)
    assert _verdict(c, "nn/third") == NOT_ALIVE
    assert NOT_ALIVE not in second and _verdict(c, "nn/second") != NOT_ALIVE


@pytest.mark.xfail(strict=True, reason=NOT_BUILT)
def test_scen_bcc_name_node(rig):
    run_name_node(rig)
