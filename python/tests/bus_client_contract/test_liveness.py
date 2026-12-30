"""Spec 109: heartbeat, liveness, verdicts.  Every case runs on a fake clock."""
from __future__ import annotations

import pytest

from . import surface
from ._rig import FakeClock, FakeTransport, beat, health, state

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


def run_restarted_node(rig):
    """A node that restarts numbers from 1 again (REQ-BCC-SEQ): its last counted seq is forgotten
    on its will (n1, whose online health then lets the next beat count), and on a fall of its
    uptime (n2), and the next beat counts. The control (n3): without any of them, a lower seq is
    still not counted."""
    c, t, k = rig.client("rx-restart")
    _quiet_name(c, "rn/a", "n1")
    _quiet_name(c, "rn/b", "n2")
    _quiet_name(c, "rn/c", "n3")
    c.start()
    k.advance(0)
    for name, node in (("rn/a", "n1"), ("rn/b", "n2"), ("rn/c", "n3")):
        t.deliver(state(name, 1, src=node))
    for seq in range(40, 44):
        for node in ("n1", "n2", "n3"):
            t.deliver(beat(node, seq))
        k.advance(5)
    assert [_verdict(c, n) for n in ("rn/a", "rn/b", "rn/c")] == ["fresh"] * 3
    t.deliver(health("n1", False))                      # n1 crashed: its will
    t.deliver(health("n1", True))                       # restarted: online, seq from 1 again
    k.advance(0)
    restarted = {"node": "n2", "interval_s": 5, "uptime_s": 0.5}
    for seq in range(1, 6):
        # n1's new beats say no uptime: only its will and online health can revive it.
        t.deliver({**beat("n1", seq), "val": {"node": "n1", "interval_s": 5}})
        t.deliver({**beat("n2", seq), "val": dict(restarted, uptime_s=0.5 + seq)} if seq > 1
                  else {**beat("n2", seq), "val": restarted})
        t.deliver({**beat("n3", seq), "val": {"node": "n3", "interval_s": 5, "uptime_s": 1000 + seq}})
        k.advance(5)
    assert surface.verdict_of(c, "rn/a") == ("fresh", "online")
    assert _verdict(c, "rn/b") == "fresh"               # its uptime fell: a restart
    assert _verdict(c, "rn/c") == NOT_ALIVE             # neither: a lower seq is not counted


def run_repeat_in_new_bytes(rig):
    """A repeated seq is not counted even when the message is not a byte copy of the last one
    (here its uptime rose): the seq decides, not the bytes."""
    c, t, k = rig.client("rx-repeat")
    _quiet_name(c, "rb/a", "n1")
    c.start()
    k.advance(0)
    t.deliver(state("rb/a", 1, src="n1"))
    for seq, at in ((10, 0), (11, 5), (12, 10)):
        k.advance_to(at)
        t.deliver(beat("n1", seq))
    k.advance_to(24)
    t.deliver({**beat("n1", 12), "val": {"node": "n1", "interval_s": 5, "uptime_s": 24}})
    k.advance_to(26)
    assert _verdict(c, "rb/a") == NOT_ALIVE


def test_scen_bcc_liveness_beat_sequence(rig):
    run_beat_sequence(rig)
    run_restarted_node(rig)
    run_repeat_in_new_bytes(rig)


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


def run_online_alone_does_not_revive(rig):
    """The node stays not alive until a beat arrives AFTER an online health state: the online
    health state alone, and a beat before it, revive nothing."""
    c, t, k = rig.client("rx-online")
    _quiet_name(c, "dn/b", "n1")
    c.start()
    k.advance(0)
    t.deliver(state("dn/b", 1, src="n1"))
    t.deliver(beat("n1", 1))
    k.advance(1)
    t.deliver(health("n1", False))
    k.advance(1)
    t.deliver(health("n1", True))
    k.advance(1)
    assert surface.verdict_of(c, "dn/b") == (NOT_ALIVE, "death-notice")
    t.deliver(beat("n1", 1))
    k.advance(0)
    assert surface.verdict_of(c, "dn/b") == ("fresh", "online")


def test_scen_bcc_death_notice(rig):
    run_death_notice(rig)
    run_online_alone_does_not_revive(rig)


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


def run_declared_late(rig):
    """A name declared, or subscribed, after the start has its own first wait from that moment."""
    c, t, k = rig.started("rx-late")
    k.advance(3600)
    c.declare_interval("late/v", 5)
    c.subscribe("late/w", lambda m: None)
    fresh = _watch(c, "late/v", "_fresh")
    assert surface.verdict_of(c, "late/v") == ("not_yet_judged", "startup")
    assert surface.verdict_of(c, "late/w") == ("not_yet_judged", "startup")
    k.advance(29)
    assert surface.verdict_of(c, "late/v") == ("not_yet_judged", "startup") and fresh == [1.0]
    k.advance(2)
    assert surface.verdict_of(c, "late/v") == ("never_received", "never-heard")
    assert surface.verdict_of(c, "late/w") == ("never_received", "never-heard")


def test_scen_bcc_unheard_node(rig):
    run_unheard_node(rig)
    run_declared_late(rig)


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


def run_link_never_up(rig):
    """A receiver whose own link never came up says so: its names read the cause `link-down`
    when their first wait ends, never `never_received`; when the link comes up it judges again."""
    c, t, k = rig.client("rx-never-up")
    t.refuse_all = True
    c.declare_interval("nu/v", 5)
    c.declare_node("nu/n", "n1")
    causes = _watch(c, "nu/v", "_cause")
    c.start()
    k.advance(29)
    assert surface.verdict_of(c, "nu/v") == ("not_yet_judged", "startup")
    k.advance(2)
    assert c.link_state() != "ok"
    assert surface.verdict_of(c, "nu/v") == ("stale", "link-down")
    assert surface.verdict_of(c, "nu/n") == (NOT_ALIVE, "link-down")
    assert "never-heard" not in causes
    t.refuse_all = False
    k.advance(31)
    assert t.up and surface.verdict_of(c, "nu/v") == ("never_received", "never-heard")


def test_scen_bcc_liveness_cause(rig):
    run_liveness_cause(rig)
    run_link_never_up(rig)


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


def run_no_open_ended_suspension(rig):
    """No suspension, interval or beat is open-ended: an infinite duration is refused with an
    error, and a beat declaring an infinite interval is dropped and counted, so it keeps nothing
    alive."""
    import math
    c, t, k = rig.started("rx-inf")
    for duration in (math.inf, float("nan")):
        with pytest.raises((ValueError, TypeError)):
            c.suspend("n1", duration)
    assert not c.health().get("suspended")
    _quiet_name(c, "inf/v", "n1")
    t.deliver(state("inf/v", 1, src="n1"))
    before = c.counters()["recv_dropped_malformed"]
    t.deliver(ns="_device/n1/heartbeat", raw=b'{"ns":"_device/n1/heartbeat","type":"heartbeat",'
              b'"src":"n1","seq":1,"val":{"node":"n1","interval_s":1e999,"uptime_s":1}}')
    assert c.counters()["recv_dropped_malformed"] - before == 1
    k.advance(100000)
    assert _verdict(c, "inf/v") == "never_received"


def test_scen_bcc_liveness_suspension(rig):
    run_suspension(rig)
    run_no_open_ended_suspension(rig)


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


def run_late_verdict_subscriber(rig):
    """A binding that subscribes to `<ns>/_fresh` after the verdict was emitted is handed the
    current value at once: it never reads an unset 0.0 for a name that is believed."""
    c, t, k = rig.started("rx-late-fresh")
    c.declare_interval("lv/v", 5)
    k.advance(1)
    late = _watch(c, "lv/v", "_fresh")
    verdicts = _watch(c, "lv/v", "_verdict")
    assert late == [1.0] and verdicts == ["not_yet_judged"]
    t.deliver(state("lv/v", 1, src=""))
    k.advance(0)
    assert 0.0 not in late and verdicts == ["not_yet_judged", "fresh"]


def test_scen_bcc_verdict_state(rig):
    run_verdict_state(rig)
    run_late_verdict_subscriber(rig)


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


def test_scen_bcc_verdict_set(rig):
    run_verdict_set(rig)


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
    run_judged_at_ticks_only(rig)
    run_interval_is_finite(rig)


def run_judged_at_ticks_only(rig):
    """A tick client reports a time-driven change at its first tick after the timeout, never
    between two ticks."""
    tick, tt, tk = rig.client("tick-2", tick_ms=250)
    tick.declare_interval("st/fast", 0.01)
    seen = _watch(tick, "st/fast", "_verdict")
    tick.start()
    tk.advance(0)
    tt.deliver(state("st/fast", 1, src=""))
    tk.advance(0.12)        # past the 0.11 s timeout, before the tick at 0.25 s
    assert seen[-1] == "fresh"
    tk.advance(0.14)
    assert seen[-1] == "stale"


def run_interval_is_finite(rig):
    import math
    c, t, k = rig.started("st-inf")
    for interval in (math.inf, float("nan"), 1e308):
        with pytest.raises(ValueError):
            c.declare_interval("st/inf", interval)
    assert surface.accepted(c.publish_state("st/inf", 1))
    assert t.named("st/inf")[-1].env["exp"] == 86400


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


def test_scen_bcc_name_node(rig):
    run_name_node(rig)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="not met in substance: a publisher on the earlier form (composebus's "
                   "ComposeIOBus) publishes `_bus/heartbeat` only, not also the new beat on "
                   "`_device/<id>/heartbeat`")
def test_scen_bcc_legacy_beat_read__earlier_publisher_also_beats_new_form():
    import time
    from composebus.bus import ComposeIOBus
    from composebus.transport_local import LocalTransport
    seen = []
    transport = LocalTransport()
    transport.subscribe_all(seen.append)
    bus = ComposeIOBus(bus_id="oldpy", global_transport=transport)
    bus.start()
    try:
        time.sleep(0.3)
    finally:
        bus.stop()
    names = {m.namespace for m in seen}
    assert "_bus/heartbeat" in names, "the earlier beat was not seen: the check observed nothing"
    assert "_device/oldpy/heartbeat" in names, sorted(names)


# --- the last counted seq of a node: forgotten on a death notice or an uptime fall, never on a live
# --- node's online health (REQ-BCC-LIVENESS-BEAT-SEQUENCE with REQ-BCC-HEALTH-STATE's 60 s health)
def _no_uptime_beat(node, seq):
    """A beat whose body carries no `uptime_s`: no uptime fall can say the node restarted."""
    return {**beat(node, seq), "val": {"node": node, "interval_s": 5}}


def _first_run(c, t, k, nodes, seqs=(40, 41, 42, 43)):
    """Each of `nodes` beats `seqs` every 5 s (uptime rising with the seq); all read fresh."""
    for node in nodes:
        _quiet_name(c, f"ls/{node}", node)
    c.start()
    k.advance(0)
    for node in nodes:
        t.deliver(state(f"ls/{node}", 1, src=node))
    for seq in seqs:
        for node in nodes:
            t.deliver(beat(node, seq))
        k.advance(5)
    assert [_verdict(c, f"ls/{n}") for n in nodes] == ["fresh"] * len(nodes)


def test_scen_bcc_liveness_beat_sequence__live_node_health_reopens_no_seq(rig):
    """The scenario as the spec writes it, with a live node's periodic online health (and its
    retained copy) between the beats: the repeat of seq 12 at 24 s is still not counted."""
    c, t, k = rig.client("rx-live-health")
    _quiet_name(c, "lh/a", "n1")
    _quiet_name(c, "lh/c", "ctl")
    c.start()
    k.advance(0)
    Beater(t, k, "ctl")
    t.deliver(state("lh/a", 1, src="n1"))
    for seq, at in ((10, 0), (11, 5), (12, 10)):
        k.advance_to(at)
        t.deliver(beat("n1", seq))
    k.advance_to(14)
    assert (_verdict(c, "lh/a"), _verdict(c, "lh/c")) == ("fresh", "fresh")
    k.advance_to(20)                                    # the control's beat at 20 s runs first
    before = c.counters()["received"]
    t.deliver(health("n1", True))                       # its 60 s health, live
    k.advance_to(22)
    t.deliver(health("n1", True), retained=True)        # and a retained health of it
    assert c.counters()["received"] - before == 2, "the healths were not read: nothing observed"
    k.advance_to(24)
    t.deliver({**beat("n1", 12), "val": {"node": "n1", "interval_s": 5, "uptime_s": 24}})
    k.advance_to(26)
    assert (_verdict(c, "lh/a"), _verdict(c, "lh/c")) == (NOT_ALIVE, "fresh")
    k.advance_to(27)
    t.deliver(beat("n1", 13))
    k.advance_to(28)
    assert (_verdict(c, "lh/a"), _verdict(c, "lh/c")) == ("fresh", "fresh")


def test_scen_bcc_liveness_beat_sequence__will_alone_forgets_the_seq(rig):
    """n1's will alone forgets its last counted seq: after its online health, its new run's beat
    from seq 1 counts. n9 (the control) gets the online health with no will: seq 1 is not counted.
    Neither new run says an uptime, so no uptime fall can stand in for the will."""
    c, t, k = rig.client("rx-will-alone")
    _first_run(c, t, k, ("n1", "n9"))
    t.deliver(health("n1", False))                      # n1's will
    k.advance(0)
    assert surface.verdict_of(c, "ls/n1") == (NOT_ALIVE, "death-notice")
    t.deliver(health("n1", True))
    t.deliver(health("n9", True))
    for seq in (1, 2, 3):
        t.deliver(_no_uptime_beat("n1", seq))
        t.deliver(_no_uptime_beat("n9", seq))
        k.advance(5)
    assert surface.verdict_of(c, "ls/n1") == ("fresh", "online")
    assert _verdict(c, "ls/n9") == NOT_ALIVE


def test_scen_bcc_liveness_beat_sequence__offline_beat_alone_forgets_the_seq(rig):
    """A beat saying `online` false is a death notice too: it alone forgets the seq."""
    c, t, k = rig.client("rx-offline-beat")
    _first_run(c, t, k, ("n1", "n9"))
    t.deliver(beat("n1", 44, online=False))
    k.advance(0)
    assert surface.verdict_of(c, "ls/n1") == (NOT_ALIVE, "death-notice")
    t.deliver(health("n1", True))
    t.deliver(health("n9", True))
    for seq in (1, 2, 3):
        t.deliver(_no_uptime_beat("n1", seq))
        t.deliver(_no_uptime_beat("n9", seq))
        k.advance(5)
    assert surface.verdict_of(c, "ls/n1") == ("fresh", "online")
    assert _verdict(c, "ls/n9") == NOT_ALIVE


def test_scen_bcc_liveness_beat_sequence__uptime_fall_alone_forgets_the_seq(rig):
    """No will and no health: n2's uptime falls, so its beat from seq 1 counts. The control n3
    beats from seq 1 with its uptime still rising: not counted."""
    c, t, k = rig.client("rx-uptime-alone")
    _first_run(c, t, k, ("n2", "n3"))
    for seq in (1, 2, 3):
        t.deliver({**beat("n2", seq), "val": {"node": "n2", "interval_s": 5, "uptime_s": seq / 2}})
        rising = {"node": "n3", "interval_s": 5, "uptime_s": 900 + seq}
        t.deliver({**beat("n3", seq), "val": rising})
        k.advance(5)
    assert _verdict(c, "ls/n2") == "fresh"
    assert _verdict(c, "ls/n3") == NOT_ALIVE


def test_scen_bcc_liveness_suspension__bounded_like_an_interval(rig):
    """A suspension, and a received beat's `interval_s`, are bounded as an interval is: up to
    1,431,655,765 s is accepted; above it a suspension is refused with an error and a beat is
    dropped and counted, so it keeps nothing alive."""
    largest = 1_431_655_765
    c, t, k = rig.started("rx-bounded")
    c.suspend("n1", largest)
    assert "n1" in c.health()["suspended"]
    for over in (largest + 1, 2e9, 1e300):
        with pytest.raises(ValueError):
            c.suspend("n2", over)
    assert "n2" not in c.health()["suspended"]
    for name, node in (("bd/a", "n3"), ("bd/b", "n4")):
        c.declare_node(name, node)              # no interval: only the node judges the name
        c.subscribe(name, lambda m: None)
    t.deliver(state("bd/a", 1, src="n3"))
    t.deliver(state("bd/b", 1, src="n4"))
    before = c.counters()["recv_dropped_malformed"]
    t.deliver(beat("n3", 1, interval_s=2e9))
    t.deliver(beat("n4", 1, interval_s=largest))
    assert c.counters()["recv_dropped_malformed"] - before == 1
    k.advance(100)
    assert (_verdict(c, "bd/a"), _verdict(c, "bd/b")) == ("never_received", "fresh")


class _NoBeatWrite(FakeTransport):
    """A transport that cannot write a heartbeat (its send raises), and writes the rest."""

    def send(self, message, qos, retain):
        if str(getattr(message, "ns", "")).endswith("/heartbeat"):
            raise OSError("this transport cannot write a heartbeat")
        return super().send(message, qos, retain)


def test_scen_bcc_heartbeat_publish__unwritable_beat_refused(rig):
    """A beat the transport cannot write is refused and counted in `send_refused_type` on the
    client's own timer: nothing raises out of it, each next beat is still tried, the link stays up
    and the health is still sent."""
    k = FakeClock()
    c, t, k = rig.started("guard-4", clock=k, transport=_NoBeatWrite(k))
    k.advance(16)
    assert c.counters()["send_refused_type"] == 4          # the beats due at 0, 5, 10 and 15 s
    assert c.link_state() == "ok" and t.named("_device/guard-4/health")
    assert not t.named("_device/guard-4/heartbeat")


# --- an uptime fall that is a replay, not a restart (REQ-BCC-LIVENESS-BEAT-SEQUENCE: a beat counts
# --- only when its seq advances; a restart is the one exception, and a replay is not one)
def _up_beat(node, seq, uptime):
    return {**beat(node, seq), "val": {"node": node, "interval_s": 5, "uptime_s": uptime}}


def test_scen_bcc_liveness_beat_sequence__replayed_old_beat_not_a_restart(rig):
    """Three nodes up for 1000 s beat seq 20 to 23 at 0, 5, 10 and 15 s, then go silent; a live
    online health of each at 20 s. At 34 s, 19 s after their last counted beat:
    * n5 is sent an old beat again (seq 21, its uptime of 5 s that run): its uptime fell, but by
      far more than a restart since its last beat could explain, so it is a replay: not counted;
    * n6 says seq 1 and uptime 24 s, exactly the 19 s since its last beat plus one interval: a
      restart, so its beat counts (the bound is "at most");
    * n7 says seq 1 and uptime 24.5 s, half a second over: not a restart, and seq 1 is no advance.
    A replay also forgets no copy of the node's messages: its last state, sent again, is still one."""
    c, t, k = rig.client("rx-replay")
    for node in ("n5", "n6", "n7"):
        _quiet_name(c, f"rp/{node}", node)
    states = []
    c.subscribe("rp/s", states.append)
    c.start()
    k.advance(0)
    for node in ("n5", "n6", "n7"):
        t.deliver(state(f"rp/{node}", 1, src=node))
    last = {"ns": "rp/s", "type": "state", "val": 7, "src": "n5", "scope": "global", "seq": 30}
    t.deliver(last)
    for seq, at in ((20, 0), (21, 5), (22, 10), (23, 15)):
        k.advance_to(at)
        for node in ("n5", "n6", "n7"):
            t.deliver(_up_beat(node, seq, 1000 + at))
    k.advance_to(20)
    for node in ("n5", "n6", "n7"):
        t.deliver(health(node, True))                   # its 60 s health: it is alive
    assert [_verdict(c, f"rp/{n}") for n in ("n5", "n6", "n7")] == ["fresh"] * 3
    k.advance_to(34)
    assert [_verdict(c, f"rp/{n}") for n in ("n5", "n6", "n7")] == [NOT_ALIVE] * 3
    before = c.counters()["received"]
    t.deliver(_up_beat("n5", 21, 1005))                 # the replay
    t.deliver(_up_beat("n6", 1, 24))                    # a restart, at the bound
    t.deliver(_up_beat("n7", 1, 24.5))                  # over it
    t.deliver(last)                                     # n5's last state again
    k.advance_to(35)
    assert [_verdict(c, f"rp/{n}") for n in ("n5", "n6", "n7")] == [NOT_ALIVE, "fresh", NOT_ALIVE]
    assert _vals_of(states) == [7], "a replay is no restart: the node's last state is still a copy"
    assert c.counters()["received"] - before == 3, "the beats were not read: nothing observed"
    t.deliver(_up_beat("n5", 24, 1039))                 # n5's own run goes on: counted
    k.advance_to(36)
    assert surface.verdict_of(c, "rp/n5") == ("fresh", "beat-resumed")


def _vals_of(messages):
    return [surface.field(m, "val") for m in messages]


# --- the order at link-up: health, then the first beat, then the held messages (REQ-BCC-HEARTBEAT-
# --- PUBLISH, REQ-BCC-HELD-QUEUE), so a receiver sees a restart before a held message of the new run
def _order(sent, cid):
    kinds = {f"_device/{cid}/health": "health", f"_device/{cid}/heartbeat": "beat"}
    return [kinds.get(s.env["ns"], s.env["ns"]) for s in sent]


def test_scen_bcc_heartbeat_publish__first_beat_before_the_held_flush(rig):
    """A message published before the start is held; at link-up the client sends its health, its
    first beat, and only then the held message. After a lost link the same: health, a beat, then
    what was held while down. The beat goes on every interval from the beat at link-up."""
    c, t, k = rig.client("order-1")
    c.publish_event("boot/e", "boot", {})
    c.start()
    k.advance(0)
    assert _order(t.sent, "order-1") == ["health", "beat", "boot/e"]
    k.advance_to(12)
    t.refuse_all = True
    t.set_link(False)
    c.publish_state("held/a", 1)
    down = len(t.sent)
    t.refuse_all = False
    k.advance_to(13.5)                                  # the first retry, 1 s after the loss
    assert c.link_state() == "ok"
    up_at = t.sent[down].t
    assert _order(t.sent[down:], "order-1")[:3] == ["health", "beat", "held/a"]
    k.advance_to(up_at + 10.5)
    beats = [s.t for s in t.named("_device/order-1/heartbeat") if s.t >= up_at]
    assert beats == pytest.approx([up_at, up_at + 5, up_at + 10])
