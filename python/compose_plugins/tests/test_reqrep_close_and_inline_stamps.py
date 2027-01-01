"""Layer 1's in-host core: the dispatch thread's stamps and close().
- every hand-off is stamped at its own arrival, also one made on the dispatch thread;
- close() on the dispatch thread never blocks and never joins itself;
- close() swaps the pending table out under the lock every resolver takes, then resolves
  outside it.
The tests of these three rules are in test_reqrep_arrival_stamps_and_held_sweep.py and
test_reqrep_close_race.py. These pin the parts of each
rule that those tests do not reach: the running job's stamp is given back after an inline
hand-off, close() on the dispatch thread ends what is pending and what is queued, a hand-off half
made when it comes is still ended, and a done-callback that close() runs may call close() again."""
from __future__ import annotations

import queue
import threading
import time
from datetime import timedelta

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import to_ms, utc_now

from reqrep_helpers import (LIVENESS_S, LONG, VERB, Bench, TOwner, bounded_by_control,
                            dispatch_round_trip, inside_hold)
from wave2_helpers import wait_for


def _held(host, deadline):
    """Hold ``host``'s dispatch thread in a layer-3 may_ask hook until the returned event is set."""
    entered, go = threading.Event(), threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            entered.set()
            assert go.wait(LONG)
        return True
    host.set_may_ask(3, hook)
    host.request("harness:slow", "other_verb", {}, request_id="slow", deadline=deadline)
    assert entered.wait(LONG)
    return go


def test_an_inline_hand_off_gives_the_running_job_its_own_stamp_back():
    """The inline hand-off is judged by the clock at its call, and the job that ran it keeps
    its own arrival. Fake clock: X pending to d = T+20 s; P pending to T+5 s, whose done-callback
    asks inline; X's answer A arrives at T+10 s; the held dispatch thread runs A at T+25 s. A's
    sweep ends P (its horizon is A's stamp), P's callback asks at T+25 s, and then A is decided by
    ITS stamp, T+10 s, before d: X is an answer. Red when the inline stamp is not given back."""
    b = Bench()
    b.allow()
    b.allow("*", "other_verb")
    b.allow("*", "no_such_verb")
    owner = b.owner(mode="hang")
    t0 = b.clock()
    x = b.request("x", deadline=t0 + timedelta(seconds=20))
    b.wait_handled(owner, 1)
    req = owner.handled[0]
    p = b.request("p", deadline=t0 + timedelta(seconds=5))
    inline = {}
    p.add_done_callback(lambda _f: inline.setdefault("fut", b.host.request(
        "harness:agent-7", "no_such_verb", {}, request_id="inline",
        deadline=b.clock() + timedelta(seconds=300))))
    go = _held(b.host, t0 + timedelta(seconds=250))
    b.clock.now = t0 + timedelta(seconds=10)
    owner._link.publish(req.reply_to, {"v": 1, "request_id": req.request_id,
                                       "to": req.stamped_by, "verb": VERB, "outcome": "answer",
                                       "payload": {"ok": True}})
    b.clock.now = t0 + timedelta(seconds=25)
    go.set()
    out_x, out_p = x.result(LONG), p.result(LONG)
    assert wait_for(lambda: "fut" in inline, LONG)
    out_inline = inline["fut"].result(LONG)
    owner.release.set()
    b.close()
    assert (out_p.outcome, out_p.reason) == ("timeout", "taken"), out_p
    assert (out_inline.outcome, out_inline.reason) == ("refusal", "unknown-verb"), out_inline
    assert (out_x.outcome, out_x.reason) == ("answer", None), (
        f"X's answer arrived at T+10 s, before d, and was judged {out_x.outcome}/{out_x.reason}: "
        "the inline hand-off's stamp was left on the job that ran it")


def test_close_on_the_dispatch_thread_ends_what_is_pending_and_queued_and_never_waits():
    """With room in the queue, close() from a done-callback returns at once, its pending
    requests end timeout(taken) once each, the hand-offs queued behind end not-delivered, a request
    after it is not-delivered at once, and the dispatch thread ends with no table or stamp left.
    "At once" for close() is bounded by the control (a round trip of the host's dispatch thread
    with nothing queued, before any request: no close() in it) and the 1 s these tests promise;
    for the request after it, by order: its future is resolved when request() returns. Once the
    dispatch thread has ended, every request before close() has ended (by order)."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    owner = TOwner(mode="hang")
    host.register_owner(owner)
    control = dispatch_round_trip(host)
    deadline = to_ms(utc_now() + timedelta(seconds=60))
    pend = [host.request("harness:a", VERB, {}, request_id=f"p{i}", deadline=deadline)
            for i in range(2)]
    assert wait_for(lambda: len(owner.handled) == 1, LONG)
    go = _held(host, deadline)
    took, ends = {}, []
    closer = host.request("harness:c", "no_such_verb", {}, request_id="closer", deadline=deadline)

    def close_it(_f):
        t = time.monotonic()
        host.close()
        took["s"] = time.monotonic() - t
    closer.add_done_callback(close_it)
    behind = [host.request("harness:b", VERB, {}, request_id=f"b{i}", deadline=deadline)
              for i in range(3)]
    for f in pend + behind:
        f.add_done_callback(lambda f: ends.append(f))
    go.set()
    assert wait_for(lambda: "s" in took, LONG)
    assert wait_for(lambda: not host._thread.is_alive(), LIVENESS_S)
    ended = [f.done() for f in pend + behind]                 # by order: the thread has ended
    after = host.request("harness:a", VERB, {}, request_id="after", deadline=deadline)
    after_done = after.done()                                 # by order: request() has returned
    owner.release.set()
    assert after_done, "a request after close() was not resolved when request() returned"
    assert ended == [True] * 5, f"requests not ended when the dispatch thread had ended: {ended}"
    got = [(f.result(LIVENESS_S).outcome, f.result(LIVENESS_S).reason) for f in pend + behind]
    inside_hold(took["s"], 5.0, "close() on the dispatch thread")     # the 5 s join it must not wait for
    bounded_by_control(took["s"], control, 1.0, "close() on the dispatch thread")
    assert got == [("timeout", "taken")] * 2 + [("refusal", "not-delivered")] * 3, got
    assert len(ends) == 5, len(ends)
    assert (after.result(LIVENESS_S).outcome, after.result(LIVENESS_S).reason) == (
        "refusal", "not-delivered")
    assert host._pending == {} and host._arrivals == {}


class _SlowPut(queue.Queue):
    """The hand-off queue, whose put sleeps first for a thread named ``late``."""

    def put(self, item, block=True, timeout=None):
        if threading.current_thread().name == "late":
            time.sleep(1.0)
        super().put(item, block, timeout)


def test_a_hand_off_half_made_when_the_dispatch_thread_closes_is_still_ended():
    """After close() on the dispatch thread, that thread stops only once no hand-off is
    queued or half made. A submitter that passed the closed check and is still inside put when the
    queue runs empty gets its ending (not-delivered); red when the thread stops at the first empty
    queue."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host._jobs = _SlowPut(RequestHost.JOBS_MAX)
    host.set_may_ask(2, lambda s, v, verified: True)
    deadline = to_ms(utc_now() + timedelta(seconds=60))
    go = _held(host, deadline)
    closer = host.request("harness:c", "no_such_verb", {}, request_id="closer", deadline=deadline)
    closer.add_done_callback(lambda _f: host.close())
    box = {}
    late = threading.Thread(name="late", daemon=True, target=lambda: box.setdefault(
        "f", host.request("harness:l", "no_such_verb", {}, request_id="late",
                          deadline=deadline)))
    late.start()
    time.sleep(0.3)                          # the late submitter holds the lock, inside put
    go.set()
    late.join(LONG)
    assert wait_for(lambda: not host._thread.is_alive(), LIVENESS_S)
    assert box["f"].done(), "a hand-off put while the closed dispatch thread stopped is never ended"
    assert (box["f"].result().outcome, box["f"].result().reason) == ("refusal", "not-delivered")


def test_a_done_callback_that_close_runs_may_call_close_again():
    """close() resolves the table it swapped out OUTSIDE the resolvers' lock, so user code in
    a done-callback (here, close() again) can neither deadlock nor raise; one ending each."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    owner = TOwner(mode="hang")
    host.register_owner(owner)
    deadline = to_ms(utc_now() + timedelta(seconds=60))
    futs = [host.request("harness:a", VERB, {}, request_id=f"x{i}", deadline=deadline)
            for i in range(3)]
    assert wait_for(lambda: len(owner.handled) == 1, LONG)
    host._call(lambda: None)
    calls = []
    futs[0].add_done_callback(lambda _f: (calls.append(1), host.close()))
    closer = threading.Thread(target=host.close, daemon=True)
    closer.start()
    closer.join(LIVENESS_S)
    ended = [f.done() for f in futs]                   # by order: close() resolves its table
    owner.release.set()
    assert not closer.is_alive(), "close() hung in a done-callback that calls close()"
    assert calls == [1]
    assert ended == [True] * 3, f"futures not ended when close() returned: {ended}"
    got = [(f.result(LIVENESS_S).outcome, f.result(LIVENESS_S).reason) for f in futs]
    assert got == [("timeout", "taken")] * 3, got
