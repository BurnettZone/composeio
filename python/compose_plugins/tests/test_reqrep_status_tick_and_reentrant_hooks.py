"""Layer 1's in-host core: a status tick, a may_ask hook that asks again, and close() called again.
- an in-process plug-in's status tick tells the host OUTSIDE the plug-in's lock, so
  PluginManager.close() on the dispatch thread cannot deadlock on it; the host still hears a run's
  last status last ("stopped" after a stop);
- a may_ask hook that asks again with the same request_id leaves no request unresolved;
- close() does not hang when it is called again and again;
- the duplicate check that is asked again after may_ask does not stand in for step 1's.
The tests of the second and third rules are also in test_reqrep_close_from_callbacks.py; the
first test here reproduces the deadlock of the first rule, with the queue cut small."""
from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import to_ms, utc_now
from compose_plugins.runner import InprocessPlugin

from reqrep_helpers import LIVENESS_S, LONG, VERB, Bench, Desk, TOwner
from wave2_helpers import wait_for


def _close_from_a_callback(desk, box):
    """A request behind a held hook, then one whose done-callback closes the manager on the
    dispatch thread; the returned event lets the held hook go."""
    gate = threading.Event()
    desk.pm.set_may_ask(3, lambda s, v, verified: s != "harness:g" or gate.wait(LONG))
    desk.allowed.add(("harness:g", "other_verb"))
    desk.request("g", "other_verb", "harness:g")

    def close(_f):
        desk.pm.close()
        box["closed"] = threading.current_thread() is desk.pm._thread
    desk.request("closer", "no_such_verb", "harness:c").add_done_callback(close)
    return gate


def _turn_failed(run, name):
    """The in-process plug-in turns failed; a tick on its own thread reports it."""
    def sick():
        raise RuntimeError("unwell")
    run.instance.health_reason = sick
    threading.Thread(target=run.tick, daemon=True, name=name).start()


def _flood(desk, count):
    def asks():
        for i in range(count):
            desk.request(f"f{i}", "no_such_verb", "harness:f")
    threading.Thread(target=asks, daemon=True, name="flood").start()


@pytest.mark.parametrize("room", [True, False], ids=["control-room", "queue-full"])
def test_manager_close_on_the_dispatch_thread_while_a_status_change_waits(room, tmp_path,
                                                                            monkeypatch):
    """The deadlock, reproduced: the hand-off queue is full (JOBS_MAX 8), an in-process plug-in
    turns failed and its tick waits for room to submit _owner_gone, and a done-callback closes the
    manager on the dispatch thread. close() returns and the dispatch thread ends. Control: the
    same with room in the queue (passes before the fix too)."""
    if not room:
        monkeypatch.setattr(RequestHost, "JOBS_MAX", 8)
    desk = Desk(tmp_path, level="inprocess")
    desk.add("owner", {"answers": [VERB]}, mode="answer")
    run = desk.pm.running("owner")
    assert isinstance(run, InprocessPlugin)
    box = {}
    gate = _close_from_a_callback(desk, box)
    if not room:
        _flood(desk, 30)
        assert wait_for(lambda: desk.pm._jobs.full(), LIVENESS_S)
    _turn_failed(run, "status-tick")
    assert wait_for(lambda: desk.pm.status("owner").startswith("failed"), LIVENESS_S)
    time.sleep(0.2)
    gate.set()
    returned = wait_for(lambda: "closed" in box, LIVENESS_S)
    ended = returned and wait_for(lambda: not desk.pm._thread.is_alive(), 10)
    print(f"\nclose returned {returned}; on the dispatch thread {box.get('closed')}; "
          f"thread ended {ended}; queue {desk.pm._jobs.qsize()}")
    assert returned, "PluginManager.close() on the dispatch thread never returned"
    assert box["closed"] and ended


class _Plain:
    """An in-process plug-in with nothing in it."""

    def __init__(self, config=None):
        self.config = config

    def start(self, bus):
        pass

    def stop(self):
        pass

    def health_reason(self):
        return None


class _Sink:
    """on_status that holds the first tell of ``held`` at its entry (as a host waiting for queue
    room would, before it takes the status in) until ``go`` is set."""

    def __init__(self, held):
        self.held, self.heard = held, []
        self.entered, self.go = threading.Event(), threading.Event()

    def __call__(self, status):
        if status.startswith(self.held) and not self.entered.is_set():
            self.entered.set()
            assert self.go.wait(LONG)
        self.heard.append(status)


def _held_tick(run, sink):
    tick = threading.Thread(target=run.tick, daemon=True)
    tick.start()
    assert sink.entered.wait(LONG)
    return tick


def test_a_status_told_late_is_followed_by_stopped_when_stop_overtook_it():
    """The ordering: a tick that took 'failed' but tells it after a stop has told 'stopped'
    leaves the host hearing 'stopped' last, never a stopped run as failed or running."""
    sink = _Sink("failed")
    run = InprocessPlugin(_Plain, None, None, sink, poll_s=3600)
    run.start()
    run.instance.health_reason = lambda: 1 / 0
    tick = _held_tick(run, sink)
    stopper = threading.Thread(target=run.stop, daemon=True)
    stopper.start()
    stopper.join(LIVENESS_S)   # before the fix stop() waits for the lock the tick holds
    sink.go.set()
    tick.join(LONG)
    stopper.join(LONG)
    print(f"\nheard {sink.heard}")
    assert sink.heard[0] == "running" and sink.heard[-1] == "stopped", sink.heard


def test_two_ticks_the_host_hears_the_later_status_last():
    """The ordering between two ticks: one takes 'degraded' and is held before it tells, a second
    takes 'running' and tells it; the host hears 'running' last."""
    sink = _Sink("degraded")
    run = InprocessPlugin(_Plain, None, None, sink, poll_s=3600)
    run.start()
    run.instance.health_reason = lambda: "slow"
    tick = _held_tick(run, sink)
    run.instance.health_reason = lambda: None
    second = threading.Thread(target=run.tick, daemon=True)
    second.start()
    second.join(LIVENESS_S)    # before the fix it waits for the lock the first tick holds
    sink.go.set()
    tick.join(LONG)
    second.join(LONG)
    run.stop()
    print(f"\nheard {sink.heard}")
    assert sink.heard[-2:] == ["running", "stopped"], sink.heard


def _host():
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    owner = TOwner(mode="hang")
    host.register_owner(owner)
    return host, owner


def test_a_may_ask_hook_that_asks_again_with_the_same_request_id_leaves_nothing_unresolved():
    """The hook asks with the same carrier and request_id while the first ask
    is decided. The inner ask is pending first, so the outer one is a duplicate: bad-request. Both
    futures end, once each, and the owner's load comes back to (0, 0) after the deadline."""
    host, owner = _host()
    futs, ends = {}, []

    def ask(name):
        fut = host.request("harness:a", VERB, {}, request_id="same",
                           deadline=to_ms(utc_now() + timedelta(seconds=1)))
        fut.add_done_callback(lambda _f: ends.append(name))
        futs[name] = fut

    def hook(stamp, verb, verified):
        if not asked:
            asked.append(1)
            ask("inner")         # on the dispatch thread, inside the outer ask's decision
        return True
    asked = []
    host.set_may_ask(2, hook)
    ask("outer")
    assert wait_for(lambda: all(f.done() for f in futs.values()), LIVENESS_S), futs
    got = {k: (f.result().outcome, f.result().reason) for k, f in futs.items()}
    load = host.owner_load(VERB)
    owner.release.set()
    host.close()
    print(f"\n{got}; ends {ends}; load {load}")
    assert got == {"inner": ("timeout", "taken"), "outer": ("refusal", "bad-request")}
    assert sorted(ends) == ["inner", "outer"] and load == (0, 0) and host._pending == {}


@pytest.mark.parametrize("first", ["off_thread", "on_dispatch"])
def test_close_called_again_and_again_returns_each_time(first, monkeypatch):
    """After the first close() the dispatch thread has ended; every later
    close() returns, also past JOBS_MAX calls (cut to 4)."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 4)
    host, owner = _host()
    if first == "on_dispatch":
        fut = host.request("harness:c", "no_such_verb", {}, request_id="c",
                           deadline=to_ms(utc_now() + timedelta(seconds=60)))
        fut.add_done_callback(lambda _f: host.close())
    else:
        host.close()
    assert wait_for(lambda: not host.dispatch_thread.is_alive(), LIVENESS_S)
    count = []
    again = threading.Thread(target=lambda: [count.append(host.close()) for _ in range(12)],
                             daemon=True)
    again.start()
    again.join(10)
    owner.release.set()
    assert len(count) == 12, f"close() number {len(count) + 2} never returned"


def test_a_request_id_already_pending_is_bad_request_before_may_ask_is_asked():
    """Step 1 refuses a request_id already pending as bad-request BEFORE may_ask is asked (the
    step order of REQ-REQREP-ENDINGS), also when the asker's consent has gone meanwhile; the
    duplicate check asked again after may_ask does not stand in for it, since there the answer would be not-allowed."""
    b = Bench()
    b.allow()
    owner = b.owner(mode="block")
    first = b.request("dup")
    b.wait_handled(owner, 1)
    b.allowed.clear()
    again = b.request("dup")
    b.settle()
    assert again.done(), "the duplicate was not ended when the dispatch thread had decided it"
    got = (again.result(LIVENESS_S).outcome, again.result(LIVENESS_S).reason)
    owner.release.set()
    ended = first.result(LONG).outcome
    b.close()
    print(f"\nagain {got}; first {ended}")
    assert got == ("refusal", "bad-request") and ended == "answer"
