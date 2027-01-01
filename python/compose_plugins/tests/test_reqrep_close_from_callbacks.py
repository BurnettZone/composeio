"""close() on the dispatch thread, and the inline stamp.

Expected, from [SPEC:REQREP-REQUEST-REPLY] (API-REQREP-LIBRARY future, IF-REQREP-WIRE dispatch): whatever
callback calls close(), it returns without waiting, every
future gets exactly one ending, a request after it is not-delivered, the dispatch thread ends, and
nothing raises or is logged as an error."""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

import pytest

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import to_ms, utc_now, utc_text

from reqrep_helpers import (LIVENESS_S, LONG, VERB, Clock, TOwner, bounded_by_control,
                            dispatch_round_trip, inside_hold)
from wave2_helpers import wait_for


class Errors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.got = []

    def emit(self, record):
        self.got.append(record.getMessage())


@pytest.fixture
def errors():
    handler = Errors()
    logging.getLogger().addHandler(handler)
    yield handler.got
    logging.getLogger().removeHandler(handler)


class Rig:
    """A host with one hanging owner, one pending request, and a count of each future's endings."""

    def __init__(self):
        self.bus = ComposeIOBus(bus_id="bus-main")
        self.host = RequestHost(self.bus, name="main")
        self.hooks = {}
        self.host.set_may_ask(2, self._hook2)
        self.host.set_may_ask(3, self._hook3)
        self.owner = TOwner(mode="hang")
        self.host.register_owner(self.owner)
        self.control = dispatch_round_trip(self.host)   # the control of close(): no close() in it
        self.futs, self.ends, self.took = {}, {}, []
        self.closed = threading.Event()

    def _hook2(self, stamp, verb, verified):
        return self.hooks.get((2, stamp), lambda: True)()

    def _hook3(self, stamp, verb, verified):
        return self.hooks.get((3, stamp), lambda: True)()

    def ask(self, rid, verb=VERB, carrier="harness:a", seconds=60, deadline=None):
        dl = deadline or to_ms(utc_now() + timedelta(seconds=seconds))
        fut = self.host.request(carrier, verb, {}, request_id=rid, deadline=dl)
        self.futs[rid] = fut
        fut.add_done_callback(lambda _f: self.ends.__setitem__(rid, self.ends.get(rid, 0) + 1))
        return fut

    def close_now(self, *_):
        if self.closed.is_set():
            return
        assert threading.current_thread() is self.host._thread, "not on the dispatch thread"
        t = time.monotonic()
        self.host.close()
        self.took.append(time.monotonic() - t)
        self.closed.set()

    def check(self, errors, after=True):
        assert self.closed.wait(LIVENESS_S), "close() on the dispatch thread never returned"
        assert wait_for(lambda: not self.host._thread.is_alive(), LIVENESS_S), "dispatch thread lives"
        inside_hold(self.took[0], 5.0, "close() on the dispatch thread")   # it never joins: 5 s is the join it avoids
        bounded_by_control(self.took[0], self.control, 1.0, "close() on the dispatch thread")
        assert wait_for(lambda: all(f.done() for f in self.futs.values()), LIVENESS_S), \
            {k: f.done() for k, f in self.futs.items()}
        assert all(n == 1 for n in self.ends.values()) and len(self.ends) == len(self.futs), self.ends
        assert self.host._pending == {} and self.host._arrivals == {}
        if after:
            late = self.ask("after-close")
            assert late.done(), "a request after close() was not resolved when request() returned"
            got = late.result(LIVENESS_S)
            assert (got.outcome, got.reason) == ("refusal", "not-delivered"), got
            assert self.host._arrivals == {}
        self.owner.release.set()          # after the table checks: its late answer is dropped
        assert wait_for(lambda: self.host._arrivals == {}, LIVENESS_S)
        assert errors == [], errors
        return {k: (f.result(0).outcome, f.result(0).reason) for k, f in self.futs.items()}


# ---- one scenario per callback kind: how close() gets onto the dispatch thread -------------- #
def _via_refusal_future(r):
    gate = threading.Event()
    r.hooks[(2, "harness:g")] = lambda: gate.wait(LONG)
    r.ask("g", "other_verb", "harness:g")
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(r.close_now)
    gate.set()


def _via_step0_future(r):
    gate = threading.Event()
    r.hooks[(2, "harness:g")] = lambda: gate.wait(LONG)
    r.ask("g", "other_verb", "harness:g")
    fut = r.host.request("harness:c", "no_such_verb", {}, request_id="bad id !", deadline=utc_now())
    r.futs["s0"] = fut
    fut.add_done_callback(lambda _f: r.ends.__setitem__("s0", r.ends.get("s0", 0) + 1))
    fut.add_done_callback(r.close_now)
    gate.set()


def _via_answer_future(r):
    r.owner.mode = "block"
    fut = r.ask("answered")
    fut.add_done_callback(r.close_now)
    r.ask("behind")
    r.owner.release.set()


def _via_expiry_future(r):
    r.ask("short", seconds=0.3).add_done_callback(r.close_now)
    r.ask("short2", seconds=0.3)


def _via_owner_gone_future(r):
    r.ask("second")
    r.futs["x"].add_done_callback(r.close_now)
    r.host._submit(lambda: r.host._owner_gone(r.host._host_peer))


def _via_may_ask(layer):
    def run(r):
        r.hooks[(layer, "harness:c")] = lambda: (r.close_now(), True)[1]
        r.ask("c", "other_verb", "harness:c")
    return run


def _via_bus_subscriber(r):
    """A subscriber of verbs/<verb>/request runs inside _queue, after the pending insert."""
    r.bus.subscribe_pattern("verbs/*", lambda *a: r.close_now())
    r.ask("published")


def _via_listener(r):
    """A reply listener of an in-process peer."""
    link = r.host.carry("harness:agent-7")
    link.listen(link.reply_to, r.close_now)
    link.publish(f"verbs/no_such_verb/request", {
        "v": 1, "request_id": "r1", "deadline": utc_text(utc_now() + timedelta(seconds=60)),
        "verb": "no_such_verb", "payload": {}})


KINDS = {"refusal": _via_refusal_future, "step0": _via_step0_future, "answer": _via_answer_future,
         "expiry": _via_expiry_future, "owner_gone": _via_owner_gone_future,
         "may_ask2": _via_may_ask(2), "may_ask3": _via_may_ask(3),
         "bus_subscriber": _via_bus_subscriber, "listener": _via_listener}


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_close_from_each_callback_kind(kind, errors):
    r = Rig()
    r.ask("x")
    assert wait_for(lambda: len(r.owner.handled) == 1, LONG)
    KINDS[kind](r)
    got = r.check(errors)
    print(f"\n{kind}: {got} took {r.took[0]*1000:.1f} ms")


# ---- close() racing an inline hand-off --------------------------------------------------------- #
def test_off_thread_close_while_a_callback_makes_inline_hand_offs(errors):
    """close() from another thread sets closed while the dispatch thread is inside a callback that
    then asks inline: that request is not-delivered and every future ends once."""
    r = Rig()
    r.ask("x")
    inside, go = threading.Event(), threading.Event()

    def cb(_f):
        inside.set()
        go.wait(LONG)
        r.ask("inline")
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(cb)
    assert inside.wait(LONG)
    closer = threading.Thread(target=r.host.close, daemon=True)
    closer.start()
    assert wait_for(lambda: r.host._closed, LIVENESS_S)
    go.set()
    closer.join(LIVENESS_S)
    assert not closer.is_alive()
    r.closed.set()
    r.took.append(0.0)
    got = r.check(errors)
    assert got["inline"] == ("refusal", "not-delivered") and got["x"] == ("timeout", "taken"), got


# ---- a second close ------------------------------------------------------------------------------ #
def _flood(r, n_threads=3, each=60):
    def go(k):
        for i in range(each):
            r.ask(f"f{k}-{i}", "no_such_verb", f"harness:f{k}")
    ts = [threading.Thread(target=go, args=(k,), daemon=True) for k in range(n_threads)]
    for t in ts:
        t.start()
    return ts


@pytest.mark.parametrize("order", ["off_first", "on_first", "on_twice"])
def test_second_close_with_a_full_queue(order, errors, monkeypatch):
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 8)
    r = Rig()
    r.ask("x")
    inside, go, between, go2 = (threading.Event() for _ in range(4))

    def cb(_f):
        inside.set()
        go.wait(LONG)
        r.close_now()
        if order == "on_twice":
            r.host.close()
        between.set()
        go2.wait(LONG)
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(cb)
    assert inside.wait(LONG)
    ts = _flood(r)
    assert wait_for(lambda: r.host._jobs.full(), LIVENESS_S)
    other = threading.Thread(target=r.host.close, daemon=True)
    if order == "off_first":
        other.start()                       # holds or waits for the submit lock, queue full
        time.sleep(0.3)
    go.set()
    assert between.wait(LIVENESS_S), "the on-thread close hung"
    if order == "on_first":
        other.start()                       # the queue is still full, the thread not yet out
        time.sleep(0.3)
    go2.set()
    if order != "on_twice":
        other.join(LIVENESS_S)
        assert not other.is_alive(), "the second close() hung"
    for t in ts:
        t.join(LIVENESS_S)
        assert not t.is_alive(), "a submitter hung"
    r.check(errors)


def test_a_queued_call_from_another_thread_is_served_when_the_thread_closes_itself(errors):
    """register_owner waits on _call; close() on the dispatch thread must not leave it waiting."""
    r = Rig()
    inside, go = threading.Event(), threading.Event()

    def cb(_f):
        inside.set()
        go.wait(LONG)
        r.close_now()
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(cb)
    assert inside.wait(LONG)
    other = TOwner("second_verb")
    waiter = threading.Thread(target=r.host.register_owner, args=(other,), daemon=True)
    waiter.start()
    time.sleep(0.2)
    go.set()
    waiter.join(LIVENESS_S)
    assert not waiter.is_alive(), "register_owner() hung"
    r.check(errors)
    other.close()


# ---- reading (a) and (b), shown ------------------------------------------------------------------ #
@pytest.mark.parametrize("where", ["on_dispatch", "off_thread"])
def test_an_answer_already_queued_when_close_comes(where, errors):
    """What each close() does with an answer that arrived before it and waits in the queue."""
    r = Rig()
    r.ask("x")
    assert wait_for(lambda: len(r.owner.handled) == 1, LONG)
    inside, go = threading.Event(), threading.Event()

    def cb(_f):
        inside.set()
        go.wait(LONG)
        if where == "on_dispatch":
            r.close_now()
    r.ask("c", "no_such_verb", "harness:c").add_done_callback(cb)
    assert inside.wait(LONG)
    req = r.owner.handled[0]
    pub = threading.Thread(target=r.owner._link.publish, args=(req.reply_to, {
        "v": 1, "request_id": req.request_id, "to": req.stamped_by, "verb": VERB,
        "outcome": "answer", "payload": {"ok": 1}}))
    pub.start()
    pub.join(5)
    t = None
    if where == "off_thread":
        t = threading.Thread(target=r.host.close, daemon=True)
        t.start()
        assert wait_for(lambda: r.host._closed, LIVENESS_S)
    go.set()
    if t:
        t.join(15)
        r.closed.set()
        r.took.append(0.0)
    got = r.check(errors, after=False)
    print(f"\n{where}: x={got['x']} unmatched={r.host.counts()['unmatched-answers']}")


# ---- re-entrancy through may_ask (inline hand-off inside a decision) ------------------------- #
def test_may_ask_hook_that_asks_with_the_same_request_id(errors):
    r = Rig()
    clock = r.host.wall = Clock()
    done = []

    def hook():
        if not done:
            done.append(1)
            r.futs["inner"] = r.host.request("harness:a", VERB, {}, request_id="same",
                                             deadline=to_ms(clock() + timedelta(seconds=1)))
        return True
    r.hooks[(2, "harness:a")] = hook
    r.futs["outer"] = r.host.request("harness:a", VERB, {}, request_id="same",
                                     deadline=to_ms(clock() + timedelta(seconds=1)))
    r.host._call(lambda: None)              # both decided: the hook asked inside the outer one's decision
    clock.step(2.0)                         # both deadlines fall (the host's clock is the test's)
    r.host._call(r.host._expire_due)
    states = {k: (f.done(), f.done() and f.result().outcome) for k, f in r.futs.items()}
    load = r.host.owner_load(VERB)
    r.owner.release.set()
    r.host.close()
    print(f"\nsame rid from may_ask: {states}, owner load after both deadlines {load}")
    assert all(f.done() for f in r.futs.values()), states


# ---- close() many times after the thread has ended -------------------------------------------- #
@pytest.mark.parametrize("first", ["off_thread", "on_dispatch"])
def test_close_repeated_past_jobs_max(first, monkeypatch):
    monkeypatch.setattr(RequestHost, "JOBS_MAX", 4)
    r = Rig()
    if first == "on_dispatch":
        r.ask("c", "no_such_verb", "harness:c").add_done_callback(r.close_now)
        assert r.closed.wait(LIVENESS_S) or r.futs["c"].done()
    else:
        r.host.close()
    count = []

    def many():
        for _ in range(8):
            r.host.close()
            count.append(1)
    t = threading.Thread(target=many, daemon=True)
    t.start()
    t.join(8)
    r.owner.release.set()
    assert len(count) == 8, f"close() number {len(count) + 1} after the first never returned"
