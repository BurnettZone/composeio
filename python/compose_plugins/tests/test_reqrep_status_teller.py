"""Layer 1's in-host core: the teller owns its thread. A status is RECORDED at the moment of its
change; it is TOLD to the host's ``publish_status`` by one thread per plug-in name, owned by the
manager, and by no caller: not a child's reader, not tick(), not enable, resume or disable. A start
that must know whether the host took its own status (released 0.5.3's rule: a failed tell of it is
a failed start) waits, with a bound, on the future of that one status, and only it ever receives
that status's error. The reproductions in test_reqrep_status_tell_*.py are kept unchanged; these
state each behaviour as an assertion:
- a slow hook delays nothing but later tells (a killed child is recorded at once, an answer is
  not delayed, a hook slower than the bound on a start's status fails the start as a failed tell
  and stops the child cleanly, never by a handshake timeout);
- a hook's error reaches only the start that waits on that status; others are logged once per
  kind and counted, and never kill a child;
- tick() returns at once while a slow hook drains a stream of statuses;
- the rest: resume() does not wait behind another operation's hook; disabling a failed child tells
  ``stopped``; a raising hook leaves disable's record ``disabled`` and disable does not raise;
- the thread's life: it starts with the first status, ends when the plug-in is stopped and nothing
  is queued, none is left after 100 cycles, and close drains with a bound and logs what is left."""
from __future__ import annotations

import dataclasses
import gc
import json
import logging
import os
import signal
import sys
import threading
import time
import weakref
from datetime import timedelta

import pytest

from compose_plugins import lifecycle as L
from compose_plugins import runner as R

from reqrep_helpers import (LIVENESS_S, LONG, SCALE, VERB, Desk, at_least, bounded_by_control,
                            control_s, inside_hold, quiet_probes)
from wave2_helpers import told, wait_for


def _desk(tmp_path, level="inprocess", mode="silent"):
    desk = Desk(tmp_path, level=level)
    desk.add("owner", {"answers": [VERB]}, mode=mode)
    desk.allowed.add(("harness:t", VERB))
    return desk


def _raw(tmp_path, *objs):
    """A file of lines the child writes onto its link as they are (the plug-in's ``raw`` order)."""
    p = tmp_path / f"raw-{time.monotonic_ns()}"
    p.write_bytes(b"".join(json.dumps(o).encode() + b"\n" for o in objs))
    return str(p)


class Hook:
    """The host's publish_status: hears (status, thread); holds the first status that starts with
    ``hold`` for ``secs`` (or until ``go``), and raises on each status that starts with ``boom``."""

    def __init__(self, desk, hold=None, secs=30.0, boom=None):
        self.hold, self.secs, self.boom = hold, secs, boom
        self.entered, self.go, self.heard = threading.Event(), threading.Event(), []
        desk.host.publish_status = self

    def __call__(self, domain, status):
        self.heard.append((status, threading.current_thread().name))
        if self.hold is not None and status.startswith(self.hold) and not self.entered.is_set():
            self.entered.set()
            self.go.wait(self.secs)
        if self.boom is not None and status.startswith(self.boom):
            raise RuntimeError(f"hook raised on {status}")

    def statuses(self):
        return [s for s, _ in self.heard]


def _quick_bound(monkeypatch, seconds):
    """A start's bound (the run's start_timeout) of ``seconds`` for the runs this test starts."""
    @dataclasses.dataclass
    class Quick(R.SubprocessPlugin):
        start_timeout: float = seconds
    monkeypatch.setattr(L, "SubprocessPlugin", Quick)


# ---- a slow hook delays nothing but later tells ----------------------------------------------- #
def test_a_child_killed_while_the_hook_holds_its_degraded_is_recorded_at_once(tmp_path):
    """A child killed while the host's hook holds its degraded: its failed is recorded and its
    request ends at once (bounded by the control, the child link's round trip, and the 3 s this
    test promises) while the hook still holds."""
    desk = _desk(tmp_path, "subprocess")
    try:
        fut = desk.request("p", deadline=desk.pm.wall() + timedelta(seconds=60))
        assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
        control = control_s(lambda: desk.do("owner"))
        hook = Hook(desk, hold="degraded", secs=2 * LIVENESS_S)
        run = desk.pm.running("owner")
        desk.do("owner", wait=False, raw=_raw(tmp_path, {"_ctl": "degraded", "reason": "a"}))
        assert hook.entered.wait(LONG)
        os.kill(run.pid, signal.SIGKILL)
        t0 = time.monotonic()
        assert wait_for(lambda: desk.pm.status("owner").startswith("failed"), LIVENESS_S), \
            desk.pm.status("owner")
        ended = fut.result(LIVENESS_S)
        took = time.monotonic() - t0
        print(f"\nkilled under a {2 * LIVENESS_S:g} s hook: recorded and the request ended in {took:.2f}s")
        inside_hold(took, 2 * LIVENESS_S, "the end of the request")
        bounded_by_control(took, control, 3.0, "the recording and the end of the request")
        hook.go.set()                           # held until here: the recording was not delayed by it
        assert (ended.outcome, ended.reason) == ("failed", "owner-stopped")
        assert desk.pm.resume("owner") == "running"
        assert desk.pm.running("owner") is not run
    finally:
        hook.go.set()
        desk.close()


def _answered(desk, rid):
    out = desk.request(rid).result(LONG)
    assert out.outcome == "answer", out


def test_an_answer_is_not_delayed_by_a_hook_that_holds_a_childs_degraded(tmp_path):
    """An answer is not delayed while the host's hook holds the child's degraded: bounded by the
    control, the same request answered before any hook held, and the 2 s this test promises."""
    desk = _desk(tmp_path, "subprocess", mode="answer")
    hook = Hook(desk, hold="degraded", secs=2 * LIVENESS_S)
    n = iter(range(3))
    try:
        control = control_s(lambda: _answered(desk, f"w{next(n)}"))   # no hook holds anything yet
        desk.do("owner", wait=False, raw=_raw(tmp_path, {"_ctl": "degraded", "reason": "a"},
                                              {"_ctl": "health"}))
        assert hook.entered.wait(LONG)
        assert wait_for(lambda: desk.pm.status("owner") == "running", LIVENESS_S)
        t0 = time.monotonic()
        got = desk.request("p").result(LONG)
        took = time.monotonic() - t0
        print(f"\nasked while the hook holds degraded: {got.outcome} in {took:.2f}s")
        assert got.outcome == "answer"
        inside_hold(took, 2 * LIVENESS_S, "the answer")
        bounded_by_control(took, control, 2.0, "the answer under the held hook")
    finally:
        hook.go.set()
        desk.close()


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_a_hook_past_the_bound_on_a_starts_running_fails_the_start_and_stops_it_cleanly(
        tmp_path, monkeypatch, level):
    """A hook that still holds a start's ``running`` at the start's bound: the start fails as a
    failed tell (TimeoutError), the run is stopped with a stop (the child exits by itself, code 0),
    never killed for a missing handshake, and the host still hears running, then stopped, in order.

    What it asserts is that ORDER, never a wall-clock margin, which a loaded machine can break
    (DEFECT-PR-128-LAYER-1-COMPOSE-51B03F): the hook holds ``running`` until the test lets it go,
    after the enable has failed; the start's wait for that tell begins only once the hook holds it
    (``_heard``, wrapped below), with a bound then too short to matter, so it ends with the hook
    still in it on any machine. A child's handshake has ``LONG``, and so does every other wait.
    The product's own bound (15 s) is not changed."""
    _quick_bound(monkeypatch, LONG)          # a child's handshake: it ends when the child is up
    desk = _desk(tmp_path, level)
    hook = None
    try:
        desk.pm.disable("owner", operator="op")
        # the disable's own ``stopped`` is told by the plug-in's teller thread, after disable has
        # returned: let it be told first, so the hook below hears only what the enable starts
        assert wait_for(lambda: desk.host.statuses[-1:] == [("owner", "stopped")], LONG), \
            desk.host.statuses
        runs = []
        hook = Hook(desk, hold="running", secs=LONG)           # held until hook.go, set below
        real = hook.__call__

        def note(domain, status):
            runs.append(desk.pm.running("owner"))
            real(domain, status)
        desk.host.publish_status = note
        heard, first = L.PluginManager._heard, [True]

        def heard_once_the_hook_holds(self, domain, start, record=False):
            if start is not None and first[0]:
                first[0] = False
                assert hook.entered.wait(LONG), "the host's hook never took the start's status"
                monkeypatch.setattr(start[0], "start_timeout", 0.2, raising=False)
            return heard(self, domain, start, record)
        monkeypatch.setattr(L.PluginManager, "_heard", heard_once_the_hook_holds)
        with pytest.raises(TimeoutError) as failed:
            desk.pm.enable("owner", operator="op")
        # the failed tell at the run's own bound (not a handshake's timeout, not the default 15 s)
        assert str(failed.value) == "publish_status took the start's status for more than 0.2s", \
            failed.value
        run = runs[0]
        assert desk.pm.running("owner") is None and desk.pm.status("owner") == "stopped"
        assert desk.pm.state("owner") == "enabled"
        assert hook.statuses() == ["running"]                  # still held: stopped waits behind
        hook.go.set()
        if level == "subprocess":
            assert run.proc.wait(LONG) == 0, run.proc.returncode    # stopped, not killed
            assert run.status == "stopped"
        assert wait_for(lambda: hook.statuses()[-1:] == ["stopped"], LONG), hook.statuses()
        print(f"\n{level}: enable failed while the hook held running; heard {hook.statuses()}")
        assert hook.statuses() == ["running", "stopped"]
        assert desk.pm.resume("owner") == "running"            # nothing was left half-started
    finally:
        if hook is not None:
            hook.go.set()
        desk.close()


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_a_hook_within_the_bound_on_a_starts_running_keeps_the_start(tmp_path, monkeypatch,
                                                                    level):
    """Control: a hook that lets go before the start's bound; the start waits for it and keeps its
    run. By order, no margin: the bound is LONG, and the test lets the hook go once it holds."""
    _quick_bound(monkeypatch, LONG)
    desk = _desk(tmp_path, level)
    try:
        desk.pm.disable("owner", operator="op")
        hook = Hook(desk, hold="running", secs=LONG)
        starts = []
        enable = threading.Thread(target=lambda: starts.append(desk.pm.enable("owner", operator="op")))
        enable.start()
        assert hook.entered.wait(LONG)
        hook.go.set()
        enable.join(LONG)
        assert starts == ["running"], starts
        run = desk.pm.running("owner")
        assert run is not None and (level == "inprocess" or run.proc.poll() is None)
    finally:
        desk.close()


def test_a_start_queued_behind_another_statuss_slow_hook_keeps_its_run(tmp_path, monkeypatch,
                                                                         caplog):
    """The bound fails a start only while the host is in the hook with the start's OWN status. A
    start whose status waits behind another status's hook (4 s, past a bound of 2 s) keeps its run,
    says so in the log, and the host hears its running after the earlier statuses."""
    _quick_bound(monkeypatch, 2.0)
    desk = _desk(tmp_path)
    hook = Hook(desk, hold="degraded", secs=LONG)             # held until the enable has passed its bound
    try:
        desk.pm.running("owner").instance.health_reason = lambda: "x"
        desk.pm.tick()
        assert hook.entered.wait(LONG)
        desk.pm.disable("owner", operator="op")
        t0 = time.monotonic()
        got = desk.pm.enable("owner", operator="op")
        took = time.monotonic() - t0
        hook.go.set()
        assert wait_for(lambda: hook.statuses()[-1:] == ["running"], LONG), hook.statuses()
        print(f"\nenable behind a held degraded: {got} after {took:.1f}s; heard {hook.statuses()}")
        assert got == "running" and desk.pm.running("owner") is not None
        assert hook.statuses() == ["degraded(x)", "stopped", "running"]
        assert any("waits behind earlier ones" in r.getMessage() for r in caplog.records)
    finally:
        desk.close()


# ---- a hook's error reaches only the start that waits on that status --------------------------- #
def test_a_hook_that_raises_on_a_childs_degraded_leaves_the_child_running(tmp_path, caplog):
    desk = _desk(tmp_path, "subprocess", mode="answer")
    hook = Hook(desk, boom="degraded")
    try:
        run = desk.pm.running("owner")
        for reason in ("a", "b"):
            desk.do("owner", wait=False, raw=_raw(tmp_path, {"_ctl": "degraded", "reason": reason},
                                                  {"_ctl": "health"}))
            assert wait_for(lambda r=reason: f"degraded({r})" in hook.statuses(), LONG)
        assert wait_for(lambda: hook.statuses().count("running") >= 2, LONG), hook.statuses()
        logged = [r for r in caplog.records if "status of owner" in r.getMessage()]
        print(f"\nheard {hook.statuses()}; status {desk.pm.status('owner')}; "
              f"raised {desk.pm._tellers['owner'].raised}; logged {len(logged)}")
        assert run.proc.poll() is None and desk.pm.running("owner") is run
        assert desk.pm.status("owner") == "running"
        assert desk.pm._tellers["owner"].raised == 2 and len(logged) == 1
        assert desk.request("p").result(LONG).outcome == "answer"
    finally:
        desk.close()


def test_another_threads_status_error_never_reaches_the_reader_or_the_recorder(tmp_path):
    desk = _desk(tmp_path, "subprocess", mode="answer")
    hook = Hook(desk, hold="degraded(a)", boom="degraded(main)")
    try:
        run = desk.pm.running("owner")
        desk.do("owner", wait=False, raw=_raw(tmp_path, {"_ctl": "degraded", "reason": "a"}))
        assert hook.entered.wait(LONG)
        desk.pm._set_status("owner", "degraded(main)")           # does not raise: it only records
        hook.go.set()
        assert wait_for(lambda: "degraded(main)" in hook.statuses(), LONG)
        time.sleep(.5)
        print(f"\nstatus {desk.pm.status('owner')!r}; child alive {run.proc.poll() is None}")
        assert run.proc.poll() is None and desk.pm.status("owner") == "degraded(main)"
        assert desk.pm._tellers["owner"].raised == 1
    finally:
        hook.go.set()
        desk.close()


def test_a_restart_while_the_hook_holds_an_old_status_gets_its_own_runnings_error(tmp_path):
    """A concurrent restart (public surface): the hook holds a tick's status while another
    host thread disables and enables; the hook raises on the new run's running. The enable raises
    that error and stops its run; the tick() caller receives nothing."""
    desk = _desk(tmp_path)
    entered, go, box = threading.Event(), threading.Event(), {}

    def hook(domain, status):
        if status == "degraded(blip)" and not entered.is_set():
            entered.set()
            go.wait(LONG)
        elif status == "running" and entered.is_set():
            raise RuntimeError("hook raised on running")
    desk.host.publish_status = hook

    def call(name, fn):
        try:
            box[name] = ("returned", fn())
        except Exception as exc:                   # noqa: BLE001 - what each caller received
            box[name] = ("raised", str(exc))

    def cycle():
        desk.pm.disable("owner", operator="op")
        return desk.pm.enable("owner", operator="op")
    try:
        desk.pm.running("owner").instance.health_reason = lambda: "blip"
        ticker = threading.Thread(target=call, args=("tick", desk.pm.tick))
        ticker.start()
        assert entered.wait(LONG)
        restart = threading.Thread(target=call, args=("enable", cycle))
        restart.start()
        time.sleep(1)
        go.set()
        restart.join(LONG)
        ticker.join(LONG)
        print(f"\nconcurrent restart: {box}")
        assert box == {"tick": ("returned", None), "enable": ("raised", "hook raised on running")}
        assert desk.pm.running("owner") is None and desk.pm.status("owner") == "stopped"
    finally:
        go.set()
        desk.close()


def test_tick_never_receives_a_hook_error(tmp_path):
    desk = _desk(tmp_path)
    hook = Hook(desk, boom="degraded")
    try:
        desk.pm.running("owner").instance.health_reason = lambda: "blip"
        assert desk.pm.tick() is None                              # it would raise if it told
        assert wait_for(lambda: "degraded(blip)" in hook.statuses(), LONG)
        assert desk.pm.status("owner") == "degraded(blip)"
        assert [name for _s, name in hook.heard] == ["status-owner"]
    finally:
        desk.close()


# ---- no caller is held by a stream of statuses ------------------------------------------------ #
def test_tick_returns_at_once_while_a_slow_hook_drains_a_stream(tmp_path):
    """Two host threads tick 40 times each, each tick a new status, while the host's hook is HELD
    in its first status: every tick() returns while the hook is still held (a tick that told the
    host would wait in the hook until it is let go, and never finish its count), the hook runs on
    the plug-in's teller thread alone, and once let go the host hears the statuses in the order of
    their probes, the newest last; the repeats told late are coalesced and counted."""
    desk = _desk(tmp_path)
    entered, release = threading.Event(), threading.Event()
    try:
        run = desk.pm.running("owner")
        quiet_probes(run)                                          # only the test's ticks probe
        n = iter(range(10 ** 6))
        run.instance.health_reason = lambda: f"n{next(n)}"
        heard, threads, inside = [], set(), [0]

        def hook(domain, status):
            threads.add(threading.current_thread().name)
            inside[0] += 1
            entered.set()
            assert release.wait(LONG)
            inside[0] -= 1
            if status.startswith("degraded(n"):
                heard.append(int(status[len("degraded(n"):-1]))
        desk.host.publish_status = hook
        coalesced = desk.pm.statuses_coalesced.get("owner", 0)
        desk.pm.tick()
        assert entered.wait(LONG), "the first status never reached the hook"
        done = [0, 0]

        def ticker(i):
            for _ in range(40):
                desk.pm.tick()
                done[i] += 1
        tickers = [threading.Thread(target=ticker, args=(i,), daemon=True) for i in range(2)]
        for t in tickers:
            t.start()
        for t in tickers:
            t.join(20)
        held = not release.is_set() and inside[0] == 1
        release.set()
        assert done == [40, 40] and held, (done, inside)        # every tick returned, hook held
        last = int(desk.pm.status("owner")[len("degraded(n"):-1])
        assert wait_for(lambda: heard[-1:] == [last], LONG), (heard[-3:], last)
        print(f"\ntwo tickers, 40 ticks each, under a held hook: heard {len(heard)}; coalesced "
              f"{desk.pm.statuses_coalesced['owner'] - coalesced}")
        assert threads == {"status-owner"}, threads
        assert heard == sorted(set(heard)) and heard[0] == 0
        assert desk.pm.statuses_coalesced["owner"] > coalesced
    finally:
        release.set()
        desk.close()


# ---- the rest ---------------------------------------------------------------------------------- #
def test_resume_does_not_wait_behind_an_enable_whose_hook_is_slow(tmp_path):
    """resume() while an enable's running is held in the host's hook returns at once: bounded by
    the control, the same resume() once nothing is held, and the 1 s this test promises."""
    desk = _desk(tmp_path)
    try:
        desk.pm.disable("owner", operator="op")
        hook = Hook(desk, hold="running", secs=2 * LIVENESS_S)
        t = threading.Thread(target=desk.pm.enable, args=("owner",), kwargs={"operator": "op"})
        t.start()
        assert hook.entered.wait(LONG)
        t0 = time.monotonic()
        got = desk.pm.resume("owner")
        took = time.monotonic() - t0
        hook.go.set()
        t.join(LONG)
        assert told(desk.pm, LIVENESS_S)
        control = control_s(lambda: desk.pm.resume("owner"))       # nothing held any more
        print(f"\nresume while enable's running is in a {2 * LIVENESS_S:g} s hook: {got} in {took:.2f}s"
              f" (control {control:.3f}s)")
        assert got == "running"
        inside_hold(took, 2 * LIVENESS_S, "resume()")
        bounded_by_control(took, control, 1.0, "resume() behind the held hook")
    finally:
        hook.go.set()
        desk.close()


def test_disabling_a_failed_child_tells_stopped(tmp_path):
    desk = _desk(tmp_path, "subprocess")
    hook = Hook(desk)
    try:
        os.kill(desk.pm.running("owner").pid, signal.SIGKILL)
        assert wait_for(lambda: desk.pm.status("owner").startswith("failed"), LONG)
        assert desk.pm.disable("owner", operator="op") == "stopped"
        assert wait_for(lambda: hook.statuses()[-1:] == ["stopped"], LIVENESS_S), hook.statuses()
        assert [s.split("(")[0] for s in hook.statuses()] == ["failed", "stopped"]
    finally:
        desk.close()


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_a_raising_hook_leaves_disable_recorded_and_does_not_raise_it(tmp_path, level):
    desk = _desk(tmp_path, level)
    hook = Hook(desk, boom="")
    try:
        assert desk.pm.disable("owner", operator="op") == "stopped"
        assert desk.pm.state("owner") == "disabled" and desk.pm.running("owner") is None
        assert wait_for(lambda: hook.statuses() == ["stopped"], LONG), hook.statuses()
        assert desk.pm._tellers["owner"].raised == 1
    finally:
        desk.close()


# ---- the thread's life --------------------------------------------------------------------------- #
def test_the_thread_starts_with_the_first_status_and_ends_when_the_plugin_stops(tmp_path):
    desk = _desk(tmp_path)
    try:
        teller = desk.pm._tellers["owner"]
        thread = teller._thread
        assert thread is not None and thread.is_alive() and thread.name == "status-owner"
        desk.pm.running("owner").instance.health_reason = lambda: "x"
        desk.pm.tick()
        assert wait_for(lambda: desk.host.statuses[-1:] == [("owner", "degraded(x)")], LONG)
        assert teller._thread is thread and thread.is_alive()      # it waits while the plug-in is up
        desk.pm.disable("owner", operator="op")
        thread.join(LONG)
        assert not thread.is_alive() and teller._thread is None
        assert desk.host.statuses[-1] == ("owner", "stopped")
        assert desk.pm.enable("owner", operator="op") == "running"
        assert teller._thread is not None and teller._thread is not thread
    finally:
        desk.close()


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_no_thread_is_left_after_many_enable_disable_cycles(tmp_path, level):
    """100 cycles in-process, 20 with a child process (each a process start), FUZZ_SCALE times: a
    thread left by one cycle is left by every one."""
    desk = _desk(tmp_path, level)
    try:
        desk.pm.disable("owner", operator="op")
        assert wait_for(lambda: desk.pm._tellers["owner"]._thread is None, LONG)
        time.sleep(.5)
        before = {t.ident for t in threading.enumerate()}
        for _ in range({"inprocess": 100, "subprocess": 20}[level] * SCALE):
            assert desk.pm.enable("owner", operator="op") == "running"
            assert desk.pm.disable("owner", operator="op") == "stopped"
        left = lambda: [t.name for t in threading.enumerate() if t.ident not in before]  # noqa
        assert wait_for(lambda: not left(), LONG), left()
        assert len(threading.enumerate()) == len(before)
    finally:
        desk.close()


def test_a_manager_dropped_without_close_is_collected_and_its_teller_thread_ends(tmp_path):
    """A host that drops its manager without close() while the plug-in is up (as a host process that
    ended, which test_resume_enabled's end_of_host plays): the teller's thread holds the manager
    weakly, so the manager is collected, with what its runs held open, and the thread ends."""
    desk = _desk(tmp_path)
    run = desk.pm.running("owner")
    run._stop.set()                                    # the run's own poll thread ends
    thread = desk.pm._tellers["owner"]._thread
    assert thread is not None and thread.is_alive()
    pm = weakref.ref(desk.pm)
    desk.pm._running.clear()
    for key in [k for k, v in L._HOLDERS.items() if v[0] == id(desk.pm)]:
        del L._HOLDERS[key]                            # as end_of_host: the process holds no module
    for name in [n for n in sys.modules if n == "owner" or n.startswith("owner.")]:
        del sys.modules[name]
    del run, desk
    for _ in range(3):
        gc.collect()
    assert wait_for(lambda: not thread.is_alive(), LONG)
    assert pm() is None


def test_close_tells_what_is_queued_within_a_bound_and_logs_what_is_left(tmp_path, caplog):
    """close() waits for a status held in the host's hook for its own bound (about 5 s; at least 4)
    and no more: the upper bound is the 8 s this test promises, by the control, close() of a
    manager with nothing held; it logs what it did not tell."""
    n = iter(range(3))
    control = control_s(lambda d: d.pm.close(), setup=lambda: _desk(tmp_path / f"control-{next(n)}"))
    desk = _desk(tmp_path)
    hook = Hook(desk, hold="degraded", secs=2 * LIVENESS_S)
    try:
        desk.pm.running("owner").instance.health_reason = lambda: "x"
        desk.pm.tick()
        assert hook.entered.wait(LONG)
        t0 = time.monotonic()
        desk.pm.close()                       # its stop's 'stopped' waits behind the held hook
        took = time.monotonic() - t0
        logged = [r.getMessage() for r in caplog.records if "not told by the close" in r.getMessage()]
        print(f"\nclose returned after {took:.1f}s; logged {logged}")
        at_least(took, 4.0, "close()")
        bounded_by_control(took, control, 8.0, "close() behind the held hook")
        assert logged == ["status of owner: 1 status(es) not told by the close"]
    finally:
        hook.go.set()


def test_a_hook_that_restarts_its_plugin_is_not_held_by_its_own_tell(tmp_path):
    """A start on the teller's own thread (a hook that calls resume) does not wait for its own
    status, which that thread can only tell after the hook returns: bounded by the control, the same
    resume() of the failed plug-in from the test's thread with nothing held, and the 1 s this test
    promises."""
    desk = _desk(tmp_path)
    took = []

    def sick():
        raise RuntimeError("sick")

    def failed():
        desk.pm.running("owner").instance.health_reason = sick
        desk.pm.tick()
        assert wait_for(lambda: desk.pm.status("owner").startswith("failed"), LONG)
        assert told(desk.pm, LIVENESS_S)                # nothing is being told: nothing held
    control = control_s(lambda _: desk.pm.resume("owner"), setup=failed)

    def hook(domain, status):
        if status.startswith("failed"):
            t0 = time.monotonic()
            took.append(desk.pm.resume("owner"))
            took.append(time.monotonic() - t0)
    desk.host.publish_status = hook
    try:
        desk.pm.running("owner").instance.health_reason = sick
        desk.pm.tick()
        assert wait_for(lambda: len(took) == 2, LONG)
        print(f"\nresume from the hook: {took[0]} in {took[1]:.2f}s")
        assert took[0] == "running"
        inside_hold(took[1], 15.0, "resume() from the hook")      # the start's own bound is 15 s
        bounded_by_control(took[1], control, 1.0, "resume() from the hook")
    finally:
        desk.close()
