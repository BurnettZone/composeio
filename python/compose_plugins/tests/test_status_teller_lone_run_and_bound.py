"""Layer 1's in-host core: a run used on its own tells its last status, and a start that stopped
waiting no longer holds the status queue past its bound.

A run used on its own (``InprocessPlugin`` or ``SubprocessPlugin`` with no manager) tells its
statuses through a ``StatusTeller`` without a thread: whoever finds nobody telling tells what is
queued. The teller that finds the queue empty lets go in the same locked block, so a status queued
just after is told by the caller that queued it, never left waiting for ever.

A start waits, with its bound, on the future of its run's first status; that status is never
coalesced or dropped while the start waits. When the wait ends at its bound with the status still
queued, or the start does not wait (it was made from inside the hook), the start cancels the future
and the status is then like any other. The status just queued is never the one dropped, so the
queue holds at most ``STATUS_QUEUE_MAX`` statuses unless that many starts really wait, and the host
hears the newest last. The drop warning is written with no lock held, so a slow log handler holds
up no other plug-in's record."""
from __future__ import annotations

import dataclasses
import logging
import random
import sys
import threading
import time
from concurrent.futures import Future

import pytest
from compose_plugins import lifecycle as L
from compose_plugins import runner as R
from reqrep_helpers import LONG, SCALE, Desk
from reqrep_helpers import VERB as DEFAULT_VERB
from wave2_helpers import told, wait_for


def _desk(tmp_path, level="inprocess", mode="silent"):
    desk = Desk(tmp_path, level=level)
    desk.add("owner", {"answers": [DEFAULT_VERB]}, mode=mode)
    return desk


def _alone(run):
    """Only the test's ticks probe ``run`` (its own poll loop is ended)."""
    run._stop.set()
    time.sleep(run.poll_s + .3)


def _quick_bound(monkeypatch, seconds):
    @dataclasses.dataclass
    class Quick(R.SubprocessPlugin):
        start_timeout: float = seconds
    monkeypatch.setattr(L, "SubprocessPlugin", Quick)


# ---- a run used on its own -------------------------------------------------------------------- #
class _GapLock:
    """The teller's lock. Once armed, the first time the telling caller leaves a locked block in
    which it found the queue empty, another thread queues ``stopped`` and calls ``tell`` (as a
    run's ``stop`` does), and the caller goes on only when that thread has finished."""

    def __init__(self, teller):
        self.teller, self.real, self.armed, self.saw_empty = teller, teller._lock, False, False

    def __enter__(self):
        self.real.__enter__()
        self.saw_empty = self.armed and not self.teller._waiting

    def __exit__(self, *exc):
        fire, self.saw_empty = self.saw_empty, False
        self.real.__exit__(*exc)
        if fire:
            self.armed = False

            def other():
                self.teller.put("stopped")
                self.teller.tell()
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(LONG)


def test_a_status_queued_as_the_teller_finds_its_queue_empty_is_told():
    """Deterministic: ``stopped`` is queued in the instant after the telling caller found the
    queue empty. It is told, and nothing is left queued."""
    heard: list = []
    teller = R.StatusTeller(heard.append, "lone")
    gap = teller._lock = _GapLock(teller)

    def sink(status):
        heard.append(status)
        gap.armed = len(heard) == 1               # armed once, by the first status told
    teller._sink = sink
    teller.put("running")
    teller.tell()
    assert not gap.armed, "the gap was never reached"
    assert heard == ["running", "stopped"]
    assert not teller._waiting and not teller._telling


class _Flaky:
    """A plug-in whose health changes at random, so each tick may record a new status."""

    def __init__(self, config):
        pass

    def start(self, bus):
        pass

    def stop(self):
        pass

    def health_reason(self):
        return f"r{random.randrange(3)}" if random.random() < .8 else None


def _stop_race():
    """One run on its own: two threads tick it while a third stops it. Returns how it ended:
    'lost' (a status left queued), 'wrong' (another status heard last) or 'ok'."""
    heard: list = []
    run = R.InprocessPlugin(_Flaky, None, None, heard.append, poll_s=.0001)
    run.start()
    go = threading.Barrier(3)

    def ticker():
        go.wait()
        for _ in range(20):
            run.tick()

    def stopper():
        go.wait()
        time.sleep(random.random() * .0005)
        run.stop()
    threads = [threading.Thread(target=f) for f in (ticker, ticker, stopper)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert wait_for(lambda: not run._teller._telling, 10)
    time.sleep(.001)
    if run._teller._waiting:
        return "lost"
    return "ok" if heard[-1] == "stopped" else "wrong"


def test_stop_races_on_a_run_used_on_its_own_leave_no_status_queued():
    """1,000 runs on their own (FUZZ_SCALE times; the long run 20,000), each with two threads
    ticking and one stopping, with a very short thread switch interval: every run ends with
    nothing queued and ``stopped`` heard last."""
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        ends = [_stop_race() for _ in range(1000 * SCALE)]
    finally:
        sys.setswitchinterval(old)
    lost, wrong = ends.count("lost"), ends.count("wrong")
    print(f"\n{len(ends)} stop races: a status left queued {lost}, another last status {wrong}")
    assert (lost, wrong) == (0, 0)


# ---- a start that stopped waiting --------------------------------------------------------------- #
class _Held:
    """A teller of the manager's kind whose sink holds the first status until ``go``."""

    def __init__(self):
        self.heard, self.entered, self.go = [], threading.Event(), threading.Event()
        self.teller = R.StatusTeller(self._sink, "x", thread=True)
        self.teller.put("stopped")
        assert self.entered.wait(LONG)

    def _sink(self, status):
        if not self.entered.is_set():
            self.entered.set()
            self.go.wait(LONG)
        self.heard.append(status)

    def drain(self):
        self.go.set()
        assert wait_for(lambda: not self.teller._waiting and not self.teller._telling, LONG)
        self.teller.close(1.0)
        return self.heard


def test_the_status_just_queued_is_never_the_one_dropped():
    """A full queue of statuses that starts really wait on: the next status is kept (the queue
    passes the bound only for them), and the host hears it last; each start gets its outcome."""
    held = _Held()
    starts = [Future() for _ in range(R.STATUS_QUEUE_MAX)]
    for start in starts:
        held.teller.put(("running", start))
    held.teller.put("stopped")
    queue = list(held.teller._waiting)
    assert len(queue) == R.STATUS_QUEUE_MAX + 1 and queue[-1] == "stopped"
    assert held.teller.dropped == 0
    heard = held.drain()
    assert heard[-1] == "stopped" and all(s.result(0) == "running" for s in starts)


def test_a_status_whose_start_stopped_waiting_may_be_dropped():
    """300 pairs of ``stopped`` and a start's ``running`` whose start then cancelled its future:
    the queue keeps its bound, the newest is last, and the host hears it last. The control: the
    same with one start still waiting keeps that start's status and gives it its outcome."""
    held = _Held()
    waiting = Future()
    for n in range(300):
        future = waiting if n == 0 else Future()
        held.teller.put("stopped")
        held.teller.put(("running", future))
        if future is not waiting:
            assert future.cancel()
    held.teller.put("stopped")
    queue = list(held.teller._waiting)
    assert len(queue) == R.STATUS_QUEUE_MAX and queue[-1] == "stopped"
    assert any(type(item) is tuple and item[1] is waiting for item in queue)
    heard = held.drain()
    assert heard[-1] == "stopped" and waiting.result(0) == "running"
    assert held.teller.dropped == 2 * 300 + 1 - R.STATUS_QUEUE_MAX


@pytest.mark.parametrize("cycles", [100, 135])
def test_restarts_behind_a_stuck_hook_keep_the_bound_and_the_newest_last(tmp_path, monkeypatch,
                                                                          cycles):
    """One host thread disables and enables while ``publish_status`` is stuck; each start's wait
    ends at its (short) bound. The queue never passes 256, and once the hook is freed the host's
    last status is the plug-in's current one. 135 cycles (271 statuses) pass the bound; 100 cycles
    (201 statuses) are the control: nothing is dropped."""
    _quick_bound(monkeypatch, .01)
    desk = _desk(tmp_path)
    try:
        assert told(desk.pm, LONG)
        entered, go, heard = threading.Event(), threading.Event(), []

        def hook(domain, status):
            if not entered.is_set():
                entered.set()
                go.wait(LONG * 10)
            heard.append(status)
        desk.host.publish_status = hook
        desk.pm.disable("owner", operator="op")
        assert entered.wait(LONG)
        teller, longest = desk.pm._tellers["owner"], 0
        for _ in range(cycles):
            desk.pm.enable("owner", operator="op")
            desk.pm.disable("owner", operator="op")
            longest = max(longest, len(teller._waiting))
        go.set()
        assert told(desk.pm, LONG * 4)
        dropped = desk.pm.statuses_dropped["owner"]
        print(f"\n{cycles} restarts behind a stuck hook: longest queue {longest}, dropped {dropped}, "
              f"last heard {heard[-1]!r}, record {desk.pm.status('owner')!r}")
        assert longest <= R.STATUS_QUEUE_MAX
        assert heard[-1] == desk.pm.status("owner") == "stopped"
        assert (dropped == 0) is (cycles == 100)
    finally:
        desk.close()


def test_starts_made_from_inside_the_hook_do_not_hold_the_queue_past_its_bound(tmp_path):
    """135 restarts (270 statuses, past the bound of 256) from inside the hook, where no start
    waits: the queue keeps its bound, the oldest are dropped, and the host's last status is the
    record."""
    desk = _desk(tmp_path)
    try:
        assert told(desk.pm, LONG)
        heard, longest, once = [], [], threading.Event()

        def hook(domain, status):
            heard.append(status)
            if not once.is_set():
                once.set()
                teller, most = desk.pm._tellers["owner"], 0
                for _ in range(135):
                    desk.pm.enable("owner", operator="op")
                    desk.pm.disable("owner", operator="op")
                    most = max(most, len(teller._waiting))
                longest.append(most)
        desk.host.publish_status = hook
        desk.pm.disable("owner", operator="op")
        assert wait_for(lambda: longest, LONG * 4)
        assert told(desk.pm, LONG * 4)
        assert longest[0] <= R.STATUS_QUEUE_MAX
        assert heard[-1] == desk.pm.status("owner") == "stopped"
        assert desk.pm.statuses_dropped["owner"] > 0
    finally:
        desk.close()


def test_a_slow_log_handler_holds_up_no_other_plugins_record(tmp_path):
    """While one plug-in's drop warning is in a log handler that takes 3 s, another plug-in's
    status is recorded at once."""
    desk = _desk(tmp_path)
    desk.add("second", {"answers": ["other_verb"]}, mode="silent", verb="other_verb")
    handler = None
    go = threading.Event()
    try:
        for domain in ("owner", "second"):
            _alone(desk.pm.running(domain))
        assert told(desk.pm, LONG)
        desk.host.publish_status = lambda d, s: go.wait(LONG) if d == "owner" else None
        in_log = threading.Event()

        class Slow(logging.Handler):
            def emit(self, record):
                if "dropped" in record.getMessage():
                    in_log.set()
                    time.sleep(3)
        handler = Slow()
        R.logger.addHandler(handler)
        run, flip = desk.pm.running("owner"), iter(range(10 ** 6))
        run.instance.health_reason = lambda: None if next(flip) % 2 else "a"
        flapper = threading.Thread(target=lambda: [run.tick() for _ in range(400)])
        flapper.start()
        assert in_log.wait(LONG)
        other = desk.pm.running("second")
        other.instance.health_reason = lambda: "o"
        t0 = time.monotonic()
        other.tick()
        took = time.monotonic() - t0
        print(f"\nanother plug-in's record during a 3 s drop warning: {took:.2f}s")
        assert desk.pm.status("second") == "degraded(o)"
        assert took < 1.0
        flapper.join(LONG)
    finally:
        go.set()
        if handler is not None:
            R.logger.removeHandler(handler)
        desk.close()
