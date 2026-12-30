"""A lifecycle call made on the request host's dispatch thread while another thread holds the
plug-in's lock, and the waits of a holder of that lock for the dispatch thread.

The rule (LOCK ORDER in ``compose_plugins.reqhost``): only a plug-in's lock is ever held while its
holder waits for the dispatch thread, and the dispatch thread never waits for a plug-in lock that
another thread holds. ``disable()`` ends the plug-in's pending requests on the dispatch thread,
which runs their done-callbacks and the ``may_ask`` hooks; it waits for that with the lock held. A
lifecycle call for that plug-in made on the dispatch thread meanwhile (``enable`` or ``disable``
from a done-callback or a hook) is refused at once with ``DispatchThreadRefused`` and changes
nothing; the disable goes on and leaves the plug-in disabled. A call on any other thread waits, as
for any held lock, until the disable is done. The same holds whatever the holder waits for: room
in the full hand-off queue behind another waiter, or what a plug-in's own ``stop`` waits for.

Nor does the dispatch thread wait for itself: a wait made on it for an outcome that only it can give
(a request's ``result()``, an ``Asker.ask`` through the host's link, also inside a plug-in's
``stop()`` that a hook's ``disable`` runs) is refused at once with ``DispatchThreadWaitRefused``.
For a plug-in in the host's process a stopped run's right to ask ends at a mark (WHEN A STOPPED RUN
ASKS NO MORE in ``compose_plugins.reqhost``); for a child, at the close of its link
(``test_reqrep_child_stop_and_its_link.py``). In the arms here: a request a run's ``stop()``
sends, on the thread that runs it, from a thread of its own that it joins with the hand-off queue
not full, or from a child in its own process, is decided under its grant, with the stop on the
dispatch thread or on another; for a plug-in in the host's process, so is one queued before a stop
on the dispatch thread with the hand-off queue full, or sent from the stop by a thread of its own
that still waits for room in it, and one sent through the kept link after the stop is
``not-allowed``. Other cases are not specified here.

Each test here waits for the thread that holds the lock with a bound, and fails rather than hangs
when it never returns; a stuck thread is a daemon and is left."""
from __future__ import annotations

import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

import logging

from compose_plugins.errors import DispatchThreadWaitRefused
from compose_plugins.lifecycle import DispatchThreadRefused, _DomainLock
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import Asker, request_namespace

from reqrep_helpers import (LIVENESS_S, LONG, VERB, Desk, TOwner, asked, bounded_by_control,
                            control_s)
from wave2_helpers import wait_for

BOUND = 10.0    # disable() returns well within it, or the call it waited for never ended


def _desk(tmp_path) -> "tuple[Desk, Path]":
    desk = Desk(tmp_path, level="inprocess")
    out = desk.add("owner", {"answers": [VERB]}, mode="block")   # handle waits for <out>.go
    desk.allowed.add(("harness:t", VERB))
    return desk, out


def _call(desk: Desk, call: str, got: list) -> None:
    try:
        got.append(getattr(desk.pm, call)("owner", operator="op"))
    except Exception as exc:                  # noqa: BLE001 - recorded for the assertion
        got.append(exc)


def _disable_in_a_thread(desk: Desk) -> "tuple[threading.Thread, list]":
    res: list = []
    t = threading.Thread(target=lambda: res.append(desk.pm.disable("owner", operator="op")),
                         daemon=True, name="test-disable")
    t.start()
    return t, res


def _close_unless_stuck(desk: Desk, out: Path, *threads: "threading.Thread | None") -> None:
    """Let the owner's handle go, and close the desk, but not when a thread is stuck: close() would
    wait for the same dispatch thread, so the test would hang instead of failing (the stuck
    threads are daemons, and are left)."""
    Path(str(out) + ".go").touch()
    if not any(t is not None and t.is_alive() for t in threads):
        desk.close()


def _held_by_another_thread(lock) -> bool:
    if lock.acquire(blocking=False):
        lock.release()
        return False
    return True


def _waits_in_put(t: "threading.Thread | None") -> bool:
    """Whether ``t`` is inside ``queue.Queue.put``, which only a full queue makes it wait in."""
    frame = sys._current_frames().get(t.ident) if t is not None else None
    while frame is not None:
        if frame.f_code.co_name == "put" and frame.f_code.co_filename.endswith("queue.py"):
            return True
        frame = frame.f_back
    return False


def _in_function(t: "threading.Thread | None", name: str) -> bool:
    """Whether ``t`` is, at any depth, inside a function called ``name``."""
    frame = sys._current_frames().get(t.ident) if t is not None else None
    while frame is not None:
        if frame.f_code.co_name == name:
            return True
        frame = frame.f_back
    return False


def _hook_on_h(desk: Desk, act) -> "tuple[threading.Event, threading.Event]":
    """A ``may_ask`` hook that, for a request carried by ``harness:h``, waits for ``go`` and then
    runs ``act`` on the dispatch thread. Returns (entered, go)."""
    entered, go = threading.Event(), threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:h":
            entered.set()
            assert go.wait(LONG)
            act()
        return True
    desk.pm.set_may_ask(3, hook)
    desk.allowed.add(("harness:h", VERB))
    return entered, go


def _slow_stop(desk: Desk, then=None) -> "tuple[threading.Event, threading.Event]":
    """The plug-in's own ``stop()`` (a test seam, as the plug-in's code) waits for ``go``, then runs
    ``then`` before the stop it had. Returns (stopping, go)."""
    inst = desk.pm.running("owner").instance
    orig = inst.stop
    stopping, go = threading.Event(), threading.Event()

    def stop():
        stopping.set()
        assert go.wait(LONG)
        if then is not None:
            then(inst)
        orig()
    inst.stop = stop
    return stopping, go


def _check_refused(desk: Desk, t: threading.Thread, res: list, got: list, pending) -> None:
    t.join(BOUND)
    assert not t.is_alive(), "disable() never returned: it waits for the dispatch thread, " \
                             "which waits for the plug-in's lock that disable() holds"
    assert res == ["stopped"]
    assert len(got) == 1 and isinstance(got[0], DispatchThreadRefused), got
    assert got[0].domain == "owner" and "nothing changed" in str(got[0])
    assert desk.pm.state("owner") == "disabled" and desk.pm.status("owner") == "stopped"
    ended = pending.result(LONG)
    assert (ended.outcome, ended.reason) == ("failed", "owner-stopped")
    later = desk.request("later").result(LONG)        # the host still decides requests
    assert (later.outcome, later.reason) == ("refusal", "down")


@pytest.mark.parametrize("call", ["enable", "disable"])
def test_a_done_callback_of_a_request_the_disable_ends_is_refused(call, tmp_path):
    """disable() ends the pending request; its done-callback, on the dispatch thread, calls
    ``call`` for the same plug-in."""
    desk, out = _desk(tmp_path)
    t = None
    try:
        pending = desk.request("r1")
        assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
        got: list = []
        pending.add_done_callback(lambda _f: _call(desk, call, got))
        t, res = _disable_in_a_thread(desk)
        _check_refused(desk, t, res, got, pending)
    finally:
        _close_unless_stuck(desk, out, t)


@pytest.mark.parametrize("call", ["enable", "disable"])
def test_a_may_ask_hook_that_runs_while_the_disable_waits_is_refused(call, tmp_path):
    """The dispatch thread is in a ``may_ask`` hook when disable() starts; once disable() holds
    the plug-in's lock and waits behind that hook, the hook calls ``call`` for the plug-in."""
    desk, out = _desk(tmp_path)
    t = None
    try:
        pending = desk.request("r1")
        assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
        entered, go, got = threading.Event(), threading.Event(), []

        def hook(stamp, verb, verified):
            if stamp == "harness:h":
                entered.set()
                assert go.wait(LONG)
                _call(desk, call, got)
            return True
        desk.pm.set_may_ask(3, hook)
        desk.allowed.add(("harness:h", VERB))
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)
        t, res = _disable_in_a_thread(desk)
        lock = desk.pm._lock("owner")
        assert wait_for(lambda: _held_by_another_thread(lock), LONG)
        go.set()
        _check_refused(desk, t, res, got, pending)
    finally:
        _close_unless_stuck(desk, out, t)


def test_a_request_decided_while_the_stop_ends_requests_is_down(tmp_path):
    """From the moment a stop starts to end the plug-in's requests until its run is gone, its verb
    is ``down``: a done-callback of an ended request that asks the verb again, on the dispatch
    thread, is refused at once, never queued to the run being stopped (which would end it later as
    ``failed(owner-stopped)``)."""
    desk, out = _desk(tmp_path)
    t = None
    try:
        pending = desk.request("r1")
        assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
        again: list = []
        pending.add_done_callback(lambda _f: again.append(desk.request("again")))
        t, res = _disable_in_a_thread(desk)
        t.join(BOUND)
        assert not t.is_alive() and res == ["stopped"]
        assert len(again) == 1
        ended = again[0].result(LONG)
        assert (ended.outcome, ended.reason) == ("refusal", "down"), ended
        assert [x[1] for x in desk.lines("owner", "handle")] == ["r1"]
    finally:
        _close_unless_stuck(desk, out, t)


def test_a_call_on_another_thread_waits_until_the_disable_is_done(tmp_path):
    """Control: the same done-callback hands its enable() to another thread, which waits for the
    plug-in's lock as usual and then runs it on the disabled plug-in, which it enables again."""
    desk, out = _desk(tmp_path)
    t = other = None
    try:
        pending = desk.request("r1")
        assert wait_for(lambda: desk.lines("owner", "handle"), LONG)
        got: list = []
        other = threading.Thread(target=_call, args=(desk, "enable", got), daemon=True)
        pending.add_done_callback(lambda _f: other.start())
        t, res = _disable_in_a_thread(desk)
        t.join(BOUND)
        assert not t.is_alive() and res == ["stopped"]
        other.join(LONG)
        assert got == ["running"] and desk.pm.state("owner") == "enabled"
    finally:
        _close_unless_stuck(desk, out, t, other)


def test_a_holder_that_waits_for_room_in_the_full_hand_off_queue_is_not_waited_for(tmp_path,
                                                                                    monkeypatch):
    """A thread that holds the plug-in's lock and waits for room in the full hand-off queue (as
    ``_end_gone`` does when a status is recorded under it, and as plug-in code that publishes from
    its ``start`` does): the dispatch thread, in a hook that calls ``enable`` for the plug-in, is
    refused, so it goes on and makes the room."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 4)
    desk, out = _desk(tmp_path)
    h = None
    try:
        entered, go, got = threading.Event(), threading.Event(), []

        def hook(stamp, verb, verified):
            if stamp == "harness:h":
                entered.set()
                assert go.wait(LONG)
                _call(desk, "enable", got)
            return True
        desk.pm.set_may_ask(3, hook)
        desk.allowed.add(("harness:h", VERB))
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)
        for _ in range(RequestHost.JOBS_MAX):
            desk.pm._submit(lambda: None)
        assert desk.pm._jobs.full()
        put = threading.Event()

        def holder():
            with desk.pm._lock("owner"):
                desk.pm._submit(lambda: None)          # waits for room, holding the lock
                put.set()
        h = threading.Thread(target=holder, daemon=True, name="test-holder")
        h.start()
        lock = desk.pm._lock("owner")
        assert wait_for(lambda: _held_by_another_thread(lock), LONG)
        go.set()
        h.join(BOUND)
        assert not h.is_alive() and put.is_set(), "the holder never got room in the queue"
        assert len(got) == 1 and isinstance(got[0], DispatchThreadRefused), got
        assert desk.pm.state("owner") == "enabled"
    finally:
        _close_unless_stuck(desk, out, h)


@pytest.mark.parametrize("call", ["enable", "disable"])
def test_two_waiters_on_the_full_hand_off_queue_and_a_hook_that_calls_for_the_plug_in(
        call, tmp_path, monkeypatch):
    """The gate's second deadlock. The plug-in's stop is past its wait for the dispatch thread, and
    the dispatch thread is in a ``may_ask`` hook; the hand-off queue fills, and an ordinary
    ``request()`` waits for room in it. Then the stop records ``stopped``, whose tell hands off the
    ending of the run's requests (``_end_gone``) with the plug-in's lock held, and finds the queue
    full too. The hook then calls ``call`` for the plug-in: it is refused at once, the dispatch
    thread makes room, and everything ends."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 8)
    desk, out = _desk(tmp_path)
    t2 = t1 = None
    try:
        got: list = []
        stopping, go_stop = _slow_stop(desk)
        entered, go_hook = _hook_on_h(desk, lambda: _call(desk, call, got))
        t2, res = _disable_in_a_thread(desk)
        assert stopping.wait(LONG)                       # past its wait for the dispatch thread
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)                        # the dispatch thread is in the hook
        asked_while_held = [desk.request(f"f{n}") for n in range(RequestHost.JOBS_MAX)]
        assert desk.pm._jobs.full()
        late: list = []
        t1 = threading.Thread(target=lambda: late.append(desk.request("t1")), daemon=True,
                              name="test-asker")
        t1.start()
        assert wait_for(lambda: _waits_in_put(t1), LONG), "the asker never found the queue full"
        go_stop.set()                                    # the stop records stopped, and tells
        assert wait_for(lambda: _in_function(t2, "_end_gone"), LONG), \
            "the stop's tell never handed off the ending of its requests"
        go_hook.set()
        t2.join(BOUND)
        assert not t2.is_alive(), "disable() never returned: it waits for the hand-off queue " \
                                  "behind the asker, which waits for the dispatch thread, which " \
                                  "waits for the plug-in's lock"
        assert res == ["stopped"]
        assert len(got) == 1 and isinstance(got[0], DispatchThreadRefused), got
        t1.join(BOUND)
        assert not t1.is_alive() and len(late) == 1
        for future in [*asked_while_held, late[0]]:
            assert future.result(LONG).outcome == "refusal"   # down: the plug-in was stopping
        assert desk.pm.state("owner") == "disabled"
    finally:
        _close_unless_stuck(desk, out, t2, t1)


def test_a_caller_that_waits_for_room_in_the_full_queue_holds_no_lock_of_the_host(tmp_path,
                                                                                  monkeypatch):
    """The other half of the rule: a caller that waits for room holds no lock of the host while it
    waits, so a second caller waits for room as well, never for the first one's lock."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 4)
    desk, out = _desk(tmp_path)
    callers: list = []
    try:
        entered, go_hook = _hook_on_h(desk, lambda: None)
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)
        held = [desk.request(f"f{n}") for n in range(RequestHost.JOBS_MAX)]
        late: list = []
        for n in range(2):
            callers.append(threading.Thread(target=lambda n=n: late.append(desk.request(f"w{n}")),
                                            daemon=True))
            callers[-1].start()
            assert wait_for(lambda: _waits_in_put(callers[-1]), LIVENESS_S), \
                "the second caller waits for something other than room: a lock the first holds"
        assert not desk.pm._submit_lock.locked(), "a caller holds the submit lock while it waits"
        go_hook.set()
        for t in callers:
            t.join(BOUND)
            assert not t.is_alive()
        assert len(late) == 2 and len(held) == RequestHost.JOBS_MAX   # each was handed off
    finally:
        _close_unless_stuck(desk, out, *callers)


@pytest.mark.parametrize("waits", ["request", "asker"])
def test_a_holder_whose_plug_in_code_waits_for_the_dispatch_thread_is_not_waited_for(
        waits, tmp_path):
    """Code the library runs under the plug-in's lock (here the plug-in's own ``stop``) waits for an
    outcome, which only the dispatch thread can give: a request made through the manager and
    waited on, or an ask of the plug-in's own ``Asker``. The dispatch thread, in a hook that calls
    ``enable`` for the plug-in, is refused at once, decides that request, and the stop goes on."""
    desk, out = _desk(tmp_path)
    t2 = None
    try:
        got, outcome = [], []

        def then(inst):
            if waits == "request":
                future = desk.request("in-stop")
                outcome.append(future.result(LONG))
            else:
                outcome.append(inst.asker.ask(VERB, {}, within_s=3))
        stopping, go_stop = _slow_stop(desk, then)
        entered, go_hook = _hook_on_h(desk, lambda: _call(desk, "enable", got))
        t2, res = _disable_in_a_thread(desk)
        assert stopping.wait(LONG)
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)
        go_stop.set()
        go_hook.set()
        t2.join(BOUND)
        assert not t2.is_alive(), "disable() never returned: its plug-in's stop waits for the " \
                                  "dispatch thread, which waits for the plug-in's lock"
        assert res == ["stopped"]
        assert len(got) == 1 and isinstance(got[0], DispatchThreadRefused), \
            f"the hook's enable was not refused at once (it waited for the lock): {got}"
        assert len(outcome) == 1 and outcome[0].outcome == "refusal", \
            f"the outcome came from no host decision: {outcome}"
        assert desk.pm.state("owner") == "disabled"
    finally:
        _close_unless_stuck(desk, out, t2)


def test_a_tick_of_a_run_whose_plug_in_stop_waits_for_room_does_not_wait_for_that_stop(
        tmp_path, monkeypatch):
    """The plug-in's own ``stop`` publishes a request through its ``request_link`` into the full
    hand-off queue. A host that kept the run calls its ``tick()`` from a hook on the dispatch
    thread: the tick must not wait for a lock of the run that the stop holds, or the stop would
    never get its room."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 8)
    desk, out = _desk(tmp_path)
    t2 = None
    try:
        run = desk.pm.running("owner")
        ticked: list = []

        def publish(inst):
            inst.request_link.publish(request_namespace(VERB), asked(
                "from-stop", deadline=desk.pm.wall() + timedelta(seconds=300)))
        stopping, go_stop = _slow_stop(desk, publish)
        entered, go_hook = _hook_on_h(desk, lambda: ticked.append(run.tick() or "ticked"))
        t2, res = _disable_in_a_thread(desk)
        assert stopping.wait(LONG)
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)
        held = [desk.request(f"f{n}") for n in range(RequestHost.JOBS_MAX)]
        assert desk.pm._jobs.full()
        go_stop.set()
        assert wait_for(lambda: _waits_in_put(t2), LONG), "the stop never waited for room"
        go_hook.set()
        t2.join(BOUND)
        assert not t2.is_alive(), "disable() never returned: the tick on the dispatch thread " \
                                  "waits for the run's lock, held by the stop that waits for room"
        assert res == ["stopped"] and ticked == ["ticked"]
        assert all(f.result(LONG).outcome == "refusal" for f in held)
    finally:
        _close_unless_stuck(desk, out, t2)


def test_a_start_on_the_dispatch_thread_that_cannot_stop_its_run_says_what_it_did(
        tmp_path, monkeypatch):
    """``enable`` from a hook on the dispatch thread starts the plug-in; the host's
    ``publish_status`` raises for the status that says it is up, and before the enable can take the
    plug-in's lock again to stop that run, another thread's ``disable`` holds it. The refusal then
    comes after an effect, and says so: the plug-in WAS started, its run was not stopped by this
    call, and no failed status was recorded. The disable goes on and stops that run."""
    desk, out = _desk(tmp_path)
    t = None
    try:
        assert desk.pm.disable("owner", operator="op") == "stopped"
        told, go_raise, armed = threading.Event(), threading.Event(), [True]
        plain = desk.host.publish_status

        def publish_status(domain, status):
            if domain == "owner" and status == "running" and armed[0]:
                armed[0] = False
                told.set()
                assert go_raise.wait(LONG)
                raise RuntimeError("the host's hook refused")
            plain(domain, status)
        desk.host.publish_status = publish_status
        got: list = []
        entered, go_hook = _hook_on_h(desk, lambda: _call(desk, "enable", got))
        go_hook.set()
        desk.request("h1", carrier="harness:h")
        assert told.wait(LONG), "the enable on the dispatch thread never started the plug-in"
        t, res = _disable_in_a_thread(desk)
        lock = desk.pm._lock("owner")
        # the ORDER this test is about, not a race it usually wins (DEFECT-PR-128-LAYER-1-COMPOSE-
        # 51B03F): when ``told`` is set the enable may still hold the lock itself, so "held by
        # another thread" alone was often the dispatch thread's own hold. Wait until the DISABLE
        # holds it and waits for the dispatch thread in RequestHost._call (its stop ends the
        # plug-in's requests there): it then holds it until the enable, failed, is refused it.
        assert wait_for(lambda: lock._owner == t.ident and _in_function(t, "_call"), LONG), \
            "the disable never held the plug-in's lock while waiting for the dispatch thread"
        go_raise.set()
        t.join(LONG)
        assert not t.is_alive() and res == ["stopped"]
        assert len(got) == 1 and isinstance(got[0], DispatchThreadRefused), got
        refused = got[0]
        assert getattr(refused, "started", None) is True, str(refused)
        assert "nothing changed" not in str(refused), str(refused)
        assert "started the plug-in" in str(refused) and "NOT stopped" in str(refused)
        assert isinstance(refused.__cause__, RuntimeError)
        assert desk.pm.state("owner") == "disabled" and desk.pm.status("owner") == "stopped"
    finally:
        _close_unless_stuck(desk, out, t)


def test_a_disabled_in_process_plug_in_that_kept_its_request_link_may_not_ask(tmp_path):
    """An in-process plug-in's code can outlive its run and keep the ``request_link`` it was given;
    once the run is stopped, an ask through it is refused ``not-allowed``, never carried."""
    desk = Desk(tmp_path, level="inprocess")
    try:
        desk.add("owner", {"answers": [VERB]}, mode="answer")
        desk.add("asker", {"asks": [VERB]})
        inst = desk.pm.running("asker").instance
        before = inst.asker.ask(VERB, {}, within_s=10)
        assert before.outcome == "answer", before        # control: asked while it runs
        assert desk.pm.disable("asker", operator="op") == "stopped"
        after = inst.asker.ask(VERB, {}, within_s=10)
        assert (after.outcome, after.reason) == ("refusal", "not-allowed"), after
    finally:
        desk.close()


def test_the_plug_in_lock():
    """The lock by itself: the dispatch thread is refused at once whenever another thread holds it,
    and takes it when it is free (re-entrant there too); any other thread waits as for a held
    lock. "At once" is bounded by the control, the dispatch thread taking the FREE lock, and the
    2 s this test promises."""
    dispatch: "list[threading.Thread]" = []
    lock = _DomainLock("p", lambda: threading.current_thread() in dispatch)
    assert lock.acquire() and lock.acquire()          # re-entrant
    outcome: dict = {}

    def as_dispatch(key):
        dispatch.append(threading.current_thread())
        try:
            with lock:
                with lock:
                    outcome[key] = "took it"
        except DispatchThreadRefused as exc:
            outcome[key] = exc

    def on_dispatch(key):
        thread = threading.Thread(target=as_dispatch, args=(key,), daemon=True)
        start = time.monotonic()
        thread.start()
        thread.join(BOUND)
        return time.monotonic() - start

    took = on_dispatch("held")
    assert isinstance(outcome.get("held"), DispatchThreadRefused), \
        f"the dispatch thread waited for the held lock: {outcome}"
    other: dict = {}
    plain = threading.Thread(target=lambda: other.setdefault("got", lock.acquire(timeout=0.2)))
    plain.start()
    plain.join(5)
    assert other == {"got": False}, "another thread waits; it is not let in"
    lock.release()
    lock.release()
    n = iter(range(3))
    control = control_s(lambda: on_dispatch(f"free-{next(n)}"))
    assert [outcome.get(f"free-{i}") for i in range(3)] == ["took it"] * 3, outcome
    bounded_by_control(took, control, 2.0, "the refusal of the held lock")
    assert lock.acquire(timeout=1)
    lock.release()
    with pytest.raises(RuntimeError):
        lock.release()


@pytest.mark.parametrize("dispatch", ["idle", "busy"])
def test_a_request_sent_from_the_plug_ins_own_stop_is_delivered(dispatch, tmp_path):
    """An in-process plug-in's own ``stop()`` sends one request through its ``request_link`` (fire
    and forget) and returns. It was sent while the plug-in ran, under its grant, so it reaches the
    owner every time: the stopped run's right to ask is taken away only behind it. ``busy``: the
    dispatch thread is in another job when the request is handed off, and is let go only after
    ``disable()`` has returned; ``idle``: it is free, over many cycles."""
    cycles = 3 if dispatch == "busy" else 40
    desk = Desk(tmp_path, level="inprocess")
    release = threading.Event()
    try:
        desk.add("asker", {"asks": [VERB]})
        owner = TOwner(VERB)
        desk.pm.register_owner(owner)

        def hold():
            assert release.wait(LONG)
        for n in range(cycles):
            if n:
                assert desk.pm.enable("asker", operator="op") == "running"
            inst = desk.pm.running("asker").instance
            plain, link = inst.stop, inst.request_link

            def stop(plain=plain, link=link, n=n):
                if dispatch == "busy":
                    release.clear()
                    desk.pm._submit(hold)              # the dispatch thread is busy meanwhile
                link.publish(request_namespace(VERB), asked(
                    f"bye-{n}", deadline=desk.pm.wall() + timedelta(seconds=300)))
                plain()
            inst.stop = stop
            assert desk.pm.disable("asker", operator="op") == "stopped"
            release.set()
        settled = threading.Event()
        desk.pm._submit(settled.set)                     # behind every request handed off
        assert settled.wait(BOUND), "the dispatch thread never got to the requests"
        refused = desk.pm.counts()["not-allowed"]
        assert refused == 0, f"{refused} of {cycles} requests sent from stop() were refused " \
                             "not-allowed: the grant was taken away before they were decided"
        assert wait_for(lambda: len(owner.handled) >= cycles, BOUND), owner.handled
        assert sorted(r.request_id for r in owner.handled) == sorted(f"bye-{n}"
                                                                    for n in range(cycles))
        after = inst.asker.ask(VERB, {}, within_s=10)  # the kept link asks no more
        assert (after.outcome, after.reason) == ("refusal", "not-allowed"), after
    finally:
        release.set()
        desk.close()


OTHER = "other_verb"


@pytest.mark.parametrize("waits", ["result", "exception", "asker"])
def test_a_hook_that_disables_a_plug_in_whose_stop_waits_on_the_dispatch_thread(waits, tmp_path):
    """The plug-in's lock is FREE: a ``may_ask`` hook on the dispatch thread
    calls ``disable`` for a plug-in whose own ``stop()`` waits for an outcome that only that
    thread can give (a request's ``result()`` or ``exception()`` with no timeout, or an ask of
    its own ``Asker``). The wait is refused at once with ``DispatchThreadWaitRefused``, the stop
    goes on, the disable returns and the host still decides requests."""
    desk = Desk(tmp_path, level="inprocess")
    stuck = False
    try:
        desk.add("p", {"asks": [OTHER]})
        desk.pm.register_owner(TOwner(OTHER))
        desk.allowed.add(("harness:t", OTHER))
        desk.allowed.add(("plugin:p", OTHER))
        inst = desk.pm.running("p").instance
        plain, in_stop = inst.stop, []
        n = iter(range(3))
        if waits == "asker":          # the control: the same wait off the dispatch thread, answered
            control = control_s(lambda: inst.asker.ask(OTHER, {}, within_s=30))
        else:
            control = control_s(lambda: getattr(desk.request(f"c{next(n)}", OTHER), waits)())

        def stop():
            started = time.monotonic()
            try:
                if waits == "asker":
                    in_stop.append(inst.asker.ask(OTHER, {}, within_s=30))
                else:
                    future = desk.request("in-stop", OTHER)
                    in_stop.append(getattr(future, waits)())
            except Exception as exc:              # noqa: BLE001 - recorded for the assertion
                in_stop.append(exc)
            in_stop.append(time.monotonic() - started)
            plain()
        inst.stop = stop
        done, got = threading.Event(), []

        def act():
            _call_on(desk, "p", got)
            done.set()
        entered, go = _hook_on_h(desk, act)
        go.set()
        desk.request("h1", carrier="harness:h")
        stuck = not done.wait(BOUND)
        assert not stuck, "the hook's disable never returned: the plug-in's stop waits on the " \
                          "dispatch thread for an outcome only that thread can give"
        assert got == ["stopped"], got
        assert len(in_stop) == 2 and isinstance(in_stop[0], DispatchThreadWaitRefused), in_stop
        bounded_by_control(in_stop[1], control, 2.0, "the refusal of the wait")
        assert in_stop[0].host == desk.pm.name and "REFUSED" in str(in_stop[0])
        assert desk.pm.state("p") == "disabled"
        later = desk.request("later", OTHER).result(BOUND)   # off the dispatch thread: a wait
        assert later.outcome == "answer", later
    finally:
        if not stuck:
            desk.close()


def _call_on(desk: Desk, domain: str, got: list) -> None:
    try:
        got.append(desk.pm.disable(domain, operator="op"))
    except Exception as exc:                  # noqa: BLE001 - recorded for the assertion
        got.append(exc)


def test_a_done_future_is_read_on_the_dispatch_thread_and_a_pending_one_is_waited_for_elsewhere(
        tmp_path):
    """Controls of the refusal: a done-callback, on the dispatch thread, reads ``result()`` of
    its own future, which is done; and a thread other than the dispatch thread waits for a
    pending future as for any future."""
    desk = Desk(tmp_path, level="inprocess")
    try:
        desk.pm.register_owner(TOwner(OTHER))
        desk.allowed.add(("harness:t", OTHER))
        seen: list = []
        future = desk.request("r1", OTHER)
        future.add_done_callback(lambda f: seen.append((threading.current_thread()
                                                        is desk.pm.dispatch_thread, f.result())))
        outcome = future.result(BOUND)
        assert outcome.outcome == "answer"
        assert wait_for(lambda: seen, BOUND) and seen[0][1] is outcome
    finally:
        desk.close()


def test_a_close_that_waits_for_a_put_that_waits_for_room_is_woken(tmp_path, monkeypatch):
    """A caller waits for room in the full hand-off queue, and another thread closes the host
    meanwhile: ``close()`` waits for that put, and is woken once the dispatch thread has made the
    room and the put is made."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 4)
    desk = Desk(tmp_path, level="inprocess")          # no plug-in: close() stops none first
    caller = closer = None
    try:
        entered, go_hook = _hook_on_h(desk, lambda: None)
        desk.request("h1", carrier="harness:h")
        assert entered.wait(LONG)
        held = [desk.request(f"f{n}") for n in range(RequestHost.JOBS_MAX)]
        late: list = []
        caller = threading.Thread(target=lambda: late.append(desk.request("w")), daemon=True)
        caller.start()
        assert wait_for(lambda: _waits_in_put(caller), LONG)
        closer = threading.Thread(target=desk.pm.close, daemon=True, name="test-closer")
        closer.start()
        assert wait_for(lambda: _in_function(closer, "wait_for"), LONG), \
            "close() did not wait for the put that waits for room"
        go_hook.set()
        caller.join(BOUND)
        closer.join(BOUND)
        assert not caller.is_alive() and len(late) == 1
        assert not closer.is_alive(), "close() was never woken after the put was made"
        assert all(f.result(BOUND).outcome == "refusal" for f in [*held, *late])
    finally:
        if not any(t is not None and t.is_alive() for t in (caller, closer)):
            desk.close()


def test_a_log_handler_that_hands_off_while_a_closed_host_drops_a_hand_off(tmp_path):
    """The host logs that a hand-off is dropped (it is closed). A log handler that itself makes a
    request of that host runs with no lock of the host held, so its request ends
    ``not-delivered`` and the first caller returns."""
    desk = Desk(tmp_path, level="inprocess")
    desk.close()
    logs = logging.getLogger("compose_plugins.reqhost")
    inner: list = []

    class Again(logging.Handler):
        def handle(self, record):             # without the handler's own lock: a stuck emit
            self.emit(record)                 # would hold it, and logging's exit waits for it
            return True

        def emit(self, record):
            if not inner and "is dropped" in record.getMessage():
                inner.append(None)
                inner.append(desk.request("from-the-handler"))
    handler = Again()
    logs.addHandler(handler)
    try:
        first: list = []
        t = threading.Thread(target=lambda: first.append(desk.request("first")), daemon=True)
        t.start()
        t.join(BOUND)
        assert not t.is_alive(), "the request never returned: the log handler waits for the " \
                                 "host's submit lock, which the request that logged holds"
        assert len(inner) == 2 and inner[1].result(BOUND).reason == "not-delivered"
        assert first[0].result(BOUND).reason == "not-delivered"
    finally:
        logs.removeHandler(handler)


# --------------------------------------------------------------------------------------------- #
# The last requests of a stopped run, wherever its stop runs
# --------------------------------------------------------------------------------------------- #
#: the stop() of the test plug-in, and what a child's stop() adds to it: one fire-and-forget
#: request of the plug-in's own, sent through its request_link before it returns
_PLAIN_STOP = '    def stop(self):\n        self._write("stop")\n'
_CHILD_BYE = (
    '        from datetime import datetime, timedelta, timezone\n'
    '        from compose_plugins.requests import request_namespace, utc_text\n'
    '        when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=300)\n'
    '        self.request_link.publish(request_namespace("decision_file"), {\n'
    '            "v": 1, "request_id": "bye-" + os.urandom(8).hex(), "verb": "decision_file",\n'
    '            "deadline": utc_text(when), "payload": {}})\n')


def _bye_from_stop(desk: Desk, inst, how: str, rid: str) -> None:
    """An in-process plug-in's own ``stop()`` (a test seam, as the plug-in's code) sends one
    request ``rid`` through its ``request_link`` before the stop it had: ``own-thread``, on the
    thread that runs the stop; ``helper-thread``, from a thread of the plug-in's own that it
    starts and joins, so the request is handed off before ``stop()`` returns."""
    plain, link = inst.stop, inst.request_link

    def send() -> None:
        link.publish(request_namespace(VERB), asked(
            rid, deadline=desk.pm.wall() + timedelta(seconds=300)))

    def stop() -> None:
        if how == "helper-thread":
            helper = threading.Thread(target=send, daemon=True, name="test-plug-in-helper")
            helper.start()
            helper.join(BOUND)
            assert not helper.is_alive(), "the plug-in's helper never handed its request off"
        else:
            send()
        plain()
    inst.stop = stop


def _byes(owner: TOwner) -> "list[str]":
    return sorted(r.request_id for r in owner.handled if r.request_id.startswith("bye-"))


@pytest.mark.parametrize("how", ["own-thread", "helper-thread", "child"])
@pytest.mark.parametrize("where", ["dispatch-thread", "another-thread"])
def test_the_requests_a_run_sends_from_its_stop_are_delivered_wherever_the_disable_runs(
        where, how, tmp_path, monkeypatch):
    """A plug-in's own ``stop()`` sends one request (fire and forget) and returns, over 10 cycles
    of enable and disable. ``disable`` runs on the dispatch thread (a ``may_ask`` hook calls it
    while the plug-in's lock is free) or on another thread. The request was handed off before
    ``stop()`` returned, under the plug-in's grant, so it reaches the owner every time, on either
    thread: the stopped run's right to ask is taken away behind every request it handed off.
    ``own-thread``: an in-process plug-in sends on the thread that runs its stop;
    ``helper-thread``: from a thread of its own, joined, with the hand-off queue not full;
    ``child``: a plug-in in its own process (only public calls; the child's reader hands the
    request off)."""
    cycles = 10
    if how == "child":
        import reqrep_helpers
        assert reqrep_helpers.PLUGIN.count(_PLAIN_STOP) == 1
        monkeypatch.setattr(reqrep_helpers, "PLUGIN",
                            reqrep_helpers.PLUGIN.replace(_PLAIN_STOP, _PLAIN_STOP + _CHILD_BYE))
    desk = Desk(tmp_path, level="subprocess" if how == "child" else "inprocess")
    stuck = False
    try:
        desk.add("asker", {"asks": [VERB]})
        owner = TOwner(VERB)
        desk.pm.register_owner(owner)
        done, got = threading.Event(), []

        def act():
            _call_on(desk, "asker", got)
            done.set()
        _, go = _hook_on_h(desk, act)
        go.set()
        for n in range(cycles):
            if n:
                assert desk.pm.enable("asker", operator="op") == "running"
            if how != "child":
                _bye_from_stop(desk, desk.pm.running("asker").instance, how, f"bye-{n}")
            if where == "dispatch-thread":
                done.clear()
                desk.request(f"h{n}", carrier="harness:h")
                stuck = not done.wait(BOUND)
                assert not stuck, "the hook's disable never returned"
            else:
                _call_on(desk, "asker", got)
        assert got == ["stopped"] * cycles, got
        desk.settle()                                    # behind every hand-off made so far
        refused = desk.pm.counts()["not-allowed"]
        assert refused == 0, f"{refused} of {cycles} requests sent from stop() were refused " \
                             f"not-allowed with the disable on the {where}: the right to ask " \
                             "was taken away before they were decided"
        assert wait_for(lambda: len(_byes(owner)) >= cycles, BOUND), _byes(owner)
        assert len(set(_byes(owner))) == cycles
    finally:
        if not stuck:
            desk.close()


def _send_through(desk: Desk, link):
    def send(rid: str) -> None:
        link.publish(request_namespace(VERB), asked(
            rid, deadline=desk.pm.wall() + timedelta(seconds=300)))
    return send


def _stop_that_sends_while_waiting_for_room(inst, send, helpers: list) -> None:
    """The plug-in's own ``stop()`` (a test seam) sends ``last`` from a thread of its own, which
    waits for room in the full hand-off queue; it returns once that thread waits there."""
    plain = inst.stop

    def stop() -> None:
        helper = threading.Thread(target=send, args=("last",), daemon=True,
                                  name="test-plug-in-helper")
        helpers.append(helper)
        helper.start()
        assert wait_for(lambda: _waits_in_put(helper), BOUND), \
            "the request sent from stop() did not wait for room in the full queue"
        plain()
    inst.stop = stop


def _fill_the_hand_off_queue(desk: Desk) -> list:
    fillers = []
    while not desk.pm._jobs.full():
        fillers.append(desk.request(f"f{len(fillers)}", "no_such_verb", carrier="harness:f"))
    return fillers


def _the_kept_link_asks_no_more(desk: Desk, owner: TOwner, send) -> None:
    send("after")                                   # the kept link, after the disable
    desk.settle()
    assert desk.pm.counts()["not-allowed"] == 1
    assert "after" not in [r.request_id for r in owner.handled]
    assert "after" not in [m.get("request_id") for m in desk.collector.requests()]
    assert "last" in [m.get("request_id") for m in desk.collector.requests()]


@pytest.mark.parametrize("sent", ["queued-before-the-stop", "waiting-for-room-from-the-stop"])
def test_the_last_requests_of_a_run_stopped_on_the_dispatch_thread_with_the_hand_off_queue_full(
        sent, tmp_path, monkeypatch):
    """The hand-off queue is FULL while a ``may_ask`` hook on the dispatch thread disables an
    in-process plug-in: no hand-off can go behind the queue then, and the dispatch thread cannot
    wait for room it alone makes. The plug-in's last request was handed off before its ``stop()``
    returned: ``queued-before-the-stop`` (sent through the kept ``request_link`` while the hook
    waits, then the queue is filled), or ``waiting-for-room-from-the-stop`` (the plug-in's
    ``stop()`` sends it from a thread of its own, which waits for room in the full queue, and
    returns). Either way it is decided under the grant it was sent with and reaches the owner.
    Then the kept link may ask no more: a request sent after the disable is refused
    ``not-allowed`` and reaches no owner."""
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 8)
    desk = Desk(tmp_path, level="inprocess")
    stuck, helpers = False, []
    try:
        desk.add("asker", {"asks": [VERB]})
        owner = TOwner(VERB)
        desk.pm.register_owner(owner)
        desk.allowed.add(("harness:f", "no_such_verb"))
        inst = desk.pm.running("asker").instance
        send = _send_through(desk, inst.request_link)
        if sent == "waiting-for-room-from-the-stop":
            _stop_that_sends_while_waiting_for_room(inst, send, helpers)
        done, got = threading.Event(), []

        def act():
            _call_on(desk, "asker", got)
            done.set()
        entered, go = _hook_on_h(desk, act)
        desk.request("h", carrier="harness:h")
        assert entered.wait(BOUND)
        if sent == "queued-before-the-stop":
            send("last")
        fillers = _fill_the_hand_off_queue(desk)
        go.set()
        stuck = not done.wait(BOUND)
        assert not stuck, "the hook's disable never returned"
        assert got == ["stopped"], got
        for helper in helpers:
            helper.join(BOUND)
            assert not helper.is_alive(), "the request from stop() never found room"
        assert all(f.result(BOUND).reason == "unknown-verb" for f in fillers)
        desk.settle()
        refused = desk.pm.counts()["not-allowed"]
        assert refused == 0, "the request handed off before stop() returned was refused " \
                             "not-allowed: with the queue full, the right to ask was taken " \
                             "away before it was decided"
        assert wait_for(lambda: "last" in [r.request_id for r in owner.handled], BOUND), \
            [r.request_id for r in owner.handled]
        _the_kept_link_asks_no_more(desk, owner, send)
    finally:
        go_on = not stuck and not any(h.is_alive() for h in helpers)
        if go_on:
            desk.close()


def test_an_ask_refused_on_the_dispatch_thread_sends_nothing_and_one_made_elsewhere_is_sent(
        tmp_path):
    """An ``Asker`` over a link of the host asks from a ``may_ask`` hook, on the dispatch thread:
    the ask is refused with ``DispatchThreadWaitRefused`` and NOTHING is sent, so no request of it
    is on the bus, reaches the owner or is counted by the host. The control: the same Asker's ask
    made on another thread is sent, is on the bus and is answered (the witnesses see a request
    that is sent)."""
    desk = Desk(tmp_path, level="inprocess")
    try:
        owner = TOwner(VERB)
        desk.pm.register_owner(owner)
        desk.allowed.add(("harness:a", VERB))
        asker = Asker(desk.pm.carry("harness:a"))
        got: list = []

        def act():
            try:
                got.append(asker.ask(VERB, {}, within_s=30, request_id="on-the-dispatch-thread"))
            except Exception as exc:          # noqa: BLE001 - recorded for the assertion
                got.append(exc)
        _, go = _hook_on_h(desk, act)
        go.set()
        assert desk.request("h", carrier="harness:h").result(BOUND).outcome == "answer"
        desk.settle()
        before = desk.pm.counts()
        assert len(got) == 1 and isinstance(got[0], DispatchThreadWaitRefused), got
        assert asker.counts()["asked"] == 0, asker.counts()
        control = asker.ask(VERB, {}, within_s=30, request_id="elsewhere")
        assert control.outcome == "answer", control
        desk.settle()
        on_bus = [m.get("request_id") for m in desk.collector.requests()]
        handled = [r.request_id for r in owner.handled]
        assert "elsewhere" in on_bus and "elsewhere" in handled, (on_bus, handled)
        assert "on-the-dispatch-thread" not in on_bus, on_bus
        assert "on-the-dispatch-thread" not in handled, handled
        assert before["answered"] == 1 and sum(before.values()) == 1, before
    finally:
        desk.close()


def test_a_kept_link_used_on_the_dispatch_thread_after_a_disable_there_is_refused(tmp_path):
    """A ``may_ask`` hook on the dispatch thread disables an in-process plug-in, then sends a
    request through the ``request_link`` the plug-in kept. That hand-off is made after the run's
    ``stop()`` returned, so it is refused ``not-allowed`` and reaches no owner; the one the
    plug-in's ``stop()`` sent on the same thread just before is delivered (the control)."""
    desk = Desk(tmp_path, level="inprocess")
    stuck = False
    try:
        desk.add("asker", {"asks": [VERB]})
        owner = TOwner(VERB)
        desk.pm.register_owner(owner)
        inst = desk.pm.running("asker").instance
        link = inst.request_link
        _bye_from_stop(desk, inst, "own-thread", "bye-in-stop")
        done, got = threading.Event(), []

        def act():
            _call_on(desk, "asker", got)
            link.publish(request_namespace(VERB), asked(
                "after-the-disable", deadline=desk.pm.wall() + timedelta(seconds=300)))
            done.set()
        _, go = _hook_on_h(desk, act)
        go.set()
        desk.request("h", carrier="harness:h")
        stuck = not done.wait(BOUND)
        assert not stuck, "the hook's disable never returned"
        assert got == ["stopped"], got
        desk.settle()
        assert desk.pm.counts()["not-allowed"] == 1, desk.pm.counts()
        assert wait_for(lambda: "bye-in-stop" in [r.request_id for r in owner.handled], BOUND)
        desk.settle()
        assert "after-the-disable" not in [r.request_id for r in owner.handled]
        assert "after-the-disable" not in [m.get("request_id") for m in desk.collector.requests()]
    finally:
        if not stuck:
            desk.close()
