"""In one process: the arrival stamps, and the sweep while the dispatch thread is held.

Expectations come from the specification and the rules below, never from the other tests of this suite:
- SCHEMA-REQREP-FIELD-BOUNDS step 2 `deadline`: `now <= deadline <= now + 300 s`, `now` the wall
  clock of the host that receives it; API-REQREP-LIBRARY `refusals`: bad-request only when the
  deadline has already passed "when the host reads it".
- requests AND answers are judged by their ARRIVAL time.
- an answer is judged late by its arrival time; "decided at d and no later".
- API-REQREP-LIBRARY `future`: EVERY outcome resolves it, and no future is ever left pending.
The suite's Bench / Clock / TOwner are used for mechanics only."""
from __future__ import annotations

import logging
import random
import threading
import time
from collections import Counter
from datetime import timedelta

import pytest

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import Owner, to_ms, utc_now

from reqrep_helpers import LIVENESS_S, LONG, VERB, Bench, TOwner, bounded_by_control
from wave2_helpers import wait_for


class Errors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def texts(self):
        return [f"{r.getMessage()} {r.exc_info[1]!r}" if r.exc_info else r.getMessage()
                for r in self.records]


@pytest.fixture
def errors():
    h = Errors()
    log = logging.getLogger("compose_plugins")
    log.addHandler(h)
    yield h
    log.removeHandler(h)


def held_bench(**kw):
    """A Bench (fake wall clock) whose dispatch thread the test holds: a layer-3 may_ask hook
    blocks for harness:slow until ``go`` is set."""
    b = Bench(**kw)
    b.allow()
    b.allow("*", "other_verb")
    entered, go = threading.Event(), threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            entered.set()
            assert go.wait(LONG)
        return True
    b.host.set_may_ask(3, hook)
    return b, entered, go


def hold(b, entered):
    b.request("slow", verb="other_verb", carrier="harness:slow",
              deadline=b.clock() + timedelta(seconds=250))
    assert entered.wait(LONG)


def answer_body(req, payload=None):
    return {"v": 1, "request_id": req.request_id, "to": req.stamped_by, "verb": req.verb,
            "outcome": "answer", "payload": payload or {"ok": True}}


# ============================================================================================= #
# 1. Control: one handed off AFTER its deadline is still bad-request (the negative side)
# ============================================================================================= #
def test_control_a_request_whose_deadline_passed_before_it_arrived_is_bad_request():
    """API-REQREP-LIBRARY refusals: bad-request when the deadline has passed when the host reads
    it. Arrival at T, deadline T - 1 ms; decided at T + 5 s. Control of the on-time side (a request handed off before its deadline)."""
    b, entered, go = held_bench()
    b.owner()
    hold(b, entered)
    t = b.clock()
    late = b.request("late", deadline=t - timedelta(milliseconds=1))
    edge = b.request("edge", deadline=t)                      # now <= deadline: on time
    b.clock.step(5)
    go.set()
    got = [(o.outcome, o.reason) for o in (late.result(LONG), edge.result(LONG))]
    b.close()
    assert got[0] == ("refusal", "bad-request"), got
    assert got[1] != ("refusal", "bad-request"), got


# ============================================================================================= #
# 2. A hand-off made ON the dispatch thread (a done-callback) is judged by a STALE clock
# ============================================================================================= #
def _inline_request(b, entered, go, lag_s, deadline_of):
    """J arrives at T and refuses at once; its future's done-callback runs on the dispatch thread
    when the held thread decides J, at T + lag_s, and asks again from there."""
    hold(b, entered)
    box = {}

    def cb(_fut):
        box["on_dispatch"] = threading.current_thread() is b.host.dispatch_thread
        box["fut"] = b.host.request("harness:agent-7", VERB, {}, request_id="inline",
                                    deadline=deadline_of(b.clock()))
    j = b.request("j", verb="no_such_verb")
    j.add_done_callback(cb)
    b.clock.step(lag_s)
    go.set()
    assert wait_for(lambda: "fut" in box, LONG)
    return box


def test_inline_request_near_300_s_from_a_done_callback_is_taken():
    """Step 2 `deadline`: now <= deadline <= now + 300 s, `now` the host's clock when it receives
    the request (its arrival). A done-callback on the dispatch thread (API-REQREP-LIBRARY:
    every future resolves there) asks with a deadline 299 s from ITS clock reading. It arrives
    when it is called. Expected: not bad-request (the owner answers). Control: the same request
    from the test thread at the same clock is an answer."""
    b, entered, go = held_bench()
    b.owner()
    box = _inline_request(b, entered, go, 10.0, lambda now: now + timedelta(seconds=299))
    inline = box["fut"].result(LONG)
    control = b.request("ctl", deadline=b.clock() + timedelta(seconds=299)).result(LONG)
    b.close()
    assert box["on_dispatch"] is True
    assert (control.outcome, control.reason) == ("answer", None), control
    assert (inline.outcome, inline.reason) == ("answer", None), (
        f"a request made at clock T+10 s with deadline T+309 s was {inline.outcome}/"
        f"{inline.reason}: judged against the stamp of the hand-off that resolved the callback's "
        f"future (T), not its own arrival")


def test_inline_request_whose_deadline_has_passed_when_made_is_bad_request():
    """The other side: from the callback (clock T + 10 s), a deadline T + 9 s has passed when the
    host reads it, so it is bad-request (API-REQREP-LIBRARY refusals)."""
    b, entered, go = held_bench()
    b.owner()
    box = _inline_request(b, entered, go, 10.0, lambda now: now - timedelta(seconds=1))
    inline = box["fut"].result(LONG)
    b.close()
    assert (inline.outcome, inline.reason) == ("refusal", "bad-request"), inline


def test_inline_answer_published_after_d_from_a_done_callback_is_late():
    """An answer is judged late by its ARRIVAL; 'the ending is decided at d and no
    later'. An in-process owner publishes its answer on its link from a done-callback that runs on
    the dispatch thread at d + 2 s (the thread decided an earlier hand-off J, which arrived at
    d - 1 s, late). The answer arrives at d + 2 s. Expected: timeout(taken), the answer unmatched.
    Control: the same publish from the test thread at d + 2 s."""
    results = {}
    for where in ("thread", "callback"):
        b, entered, go = held_bench()
        owner = b.owner(mode="hang")
        d = b.clock() + timedelta(seconds=10)
        x = b.request("x", deadline=d)
        b.wait_handled(owner, 1)
        req = owner.handled[0]
        hold(b, entered)
        b.clock.now = d - timedelta(seconds=1)
        j = b.request("j", verb="no_such_verb")          # J arrives at d - 1 s
        if where == "callback":
            j.add_done_callback(lambda _f: owner._link.publish(req.reply_to, answer_body(req)))
        b.clock.now = d + timedelta(seconds=2)
        if where == "thread":
            owner._link.publish(req.reply_to, answer_body(req))   # arrives at d + 2 s
        go.set()
        out = x.result(LONG)
        b.settle()
        results[where] = ((out.outcome, out.reason), b.host.counts()["unmatched-answers"])
        owner.release.set()
        b.close()
    assert results["thread"] == (("timeout", "taken"), 1), results
    assert results["callback"] == (("timeout", "taken"), 1), (
        f"an answer published at d + 2 s on the dispatch thread was taken: {results}")


# ============================================================================================= #
# 3. A wall clock that steps back (a known limit)
# ============================================================================================= #
@pytest.mark.parametrize("after", ["stays-back", "returns-forward"])
def test_clock_step_back_what_the_sweep_does(after):
    """Measurement, not a spec assertion (the spec gives no rule for a wall clock that steps back;
    RISK limit-clock: each host checks with its own wall clock). The code's own account is that
    a step back 'holds the sweep at that stamp until that hand-off runs'. Here: hand-off A arrives
    at d + 1 s, the clock then steps back 6 s, and the owner's answer B arrives at d - 5 s, behind
    A. Before the dispatch thread decides them the clock either stays back or returns to d + 3 s."""
    b, entered, go = held_bench()
    owner = b.owner(mode="hang")
    d = b.clock() + timedelta(seconds=10)
    x = b.request("x", deadline=d)
    b.wait_handled(owner, 1)
    req = owner.handled[0]
    hold(b, entered)
    b.clock.now = d + timedelta(seconds=1)
    b.request("a", verb="no_such_verb")                   # A, stamped d + 1 s
    b.clock.now = d - timedelta(seconds=5)                # the wall clock steps back
    owner._link.publish(req.reply_to, answer_body(req))   # B, stamped d - 5 s
    if after == "returns-forward":
        b.clock.now = d + timedelta(seconds=3)
    go.set()
    out = x.result(LONG)
    b.settle()
    counts = b.host.counts()
    owner.release.set()
    left = dict(b.host._arrivals)
    b.close()
    print(f"\nstep back, then {after}: X ended {out.outcome}/{out.reason}; unmatched "
          f"{counts['unmatched-answers']}; arrivals left {len(left)}")
    assert left == {}
    assert (out.outcome, out.reason) in {("answer", None), ("timeout", "taken")}


# ============================================================================================= #
# 4. close() during a held sweep, and the stamps it leaves
# ============================================================================================= #
def test_close_during_a_held_sweep_resolves_everything_once_and_leaves_no_stamp(errors):
    """When close() gives up its join, every job still run ends at once and no future
    is left pending; one ending each. Real clock. The dispatch thread is held 6.5 s (past
    close()'s 5 s join). During the hold: requests whose deadlines fall, an owner answer that
    arrives before its d, one after its d, a hand-off queued behind; close() at 0.3 s."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    entered = threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            entered.set()
            time.sleep(6.5)
        return True
    host.set_may_ask(3, hook)
    owner = TOwner(mode="hang")
    host.register_owner(owner)
    now = utc_now()
    futs, calls = [], Counter()

    def track(f, name):
        f.add_done_callback(lambda _f: calls.__setitem__(name, calls[name] + 1))
        futs.append((name, f))
    for i in range(3):                      # pending before the hold, taken
        track(host.request("harness:a", VERB, {}, request_id=f"p{i}",
                           deadline=to_ms(now + timedelta(milliseconds=600 + 100 * i))), f"p{i}")
    assert wait_for(lambda: len(owner.handled) >= 1, LONG)
    track(host.request("harness:slow", "other_verb", {}, request_id="slow",
                       deadline=to_ms(now + timedelta(seconds=60))), "slow")
    assert entered.wait(LONG)
    req = owner.handled[0]
    owner._link.publish(req.reply_to, answer_body(req))          # arrives before p0's d
    for i in range(4):                                           # queued behind the hold
        track(host.request("harness:b", VERB, {}, request_id=f"b{i}",
                           deadline=to_ms(utc_now() + timedelta(seconds=2))), f"b{i}")
    time.sleep(0.3)
    t = time.monotonic()
    raised = None
    try:
        host.close()
    except Exception as exc:                 # noqa: BLE001
        raised = exc
    took = time.monotonic() - t
    assert wait_for(lambda: not host._thread.is_alive(), LIVENESS_S)
    owner.release.set()
    unresolved = [n for n, f in futs if not f.done()]
    outs = {n: (f.result().outcome, f.result().reason) for n, f in futs if f.done()}
    print(f"\nclose took {took:.1f}s raised {raised!r}; outcomes {outs}; "
          f"arrivals {len(host._arrivals)}; pending {len(host._pending)}; errors {errors.texts()}")
    assert raised is None
    assert unresolved == [], unresolved
    assert all(c == 1 for c in calls.values()) and len(calls) == len(futs), calls
    # the owner, let go above, answers after close(): its hand-off is stamped, then dropped as
    # closed and its stamp removed; a stamp that is left is never removed, and fails here
    assert wait_for(lambda: owner.running == 0 and not host._arrivals, LONG), host._arrivals
    assert host._pending == {}
    assert errors.texts() == []


def test_close_from_a_done_callback_while_the_hand_off_queue_is_full():
    """API-REQREP-LIBRARY: futures resolve on the dispatch thread, so a done-callback may call
    close() there (another test checks this with room in the queue). Here the hand-off queue
    (JOBS_MAX 4,096) is full and submitters wait for room. Expected: close() returns,
    the dispatch thread ends, and every future resolves; no deadlock."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    go = threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            assert go.wait(LONG)
        return True
    host.set_may_ask(3, hook)
    host.register_owner(TOwner())
    deadline = to_ms(utc_now() + timedelta(seconds=120))
    slow = host.request("harness:slow", "other_verb", {}, request_id="slow", deadline=deadline)
    closer = host.request("harness:c", "no_such_verb", {}, request_id="closer", deadline=deadline)
    closed = threading.Event()

    def close_it(_f):
        host.close()
        closed.set()
    closer.add_done_callback(close_it)
    futs = []
    lock = threading.Lock()

    def flood(k):
        for i in range(1200):
            f = host.request(f"harness:f{k}", "no_such_verb", {}, request_id=f"f{k}-{i}",
                             deadline=deadline)
            with lock:
                futs.append(f)
    threads = [threading.Thread(target=flood, args=(k,), daemon=True) for k in range(4)]
    for th in threads:
        th.start()
    assert wait_for(lambda: host._jobs.full(), 30), host._jobs.qsize()
    time.sleep(0.2)
    go.set()
    ok = closed.wait(LIVENESS_S)
    ended = wait_for(lambda: not host._thread.is_alive(), LIVENESS_S)
    for th in threads:
        th.join(10)
    stuck = [th for th in threads if th.is_alive()]
    with lock:
        unresolved = sum(1 for f in futs if not f.done())
    print(f"\nclose from the callback returned: {ok}; dispatch ended: {ended}; flood threads "
          f"stuck: {len(stuck)}; futures {len(futs)}, unresolved {unresolved}; "
          f"queue {host._jobs.qsize()}")
    assert ok and ended and not stuck and unresolved == 0
    if not ok:
        go.set()


# ============================================================================================= #
# 5. The stamps under random load: none leaks, every future once, the sweep keeps pace
# ============================================================================================= #
def _fuzz_once(seed):
    rnd = random.Random(seed)
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main", request_queue_limit=16)
    host.set_may_ask(2, lambda s, v, verified: True)

    def hook(stamp, verb, verified):
        if stamp == "harness:slowish":
            time.sleep(rnd.uniform(0.0, 0.03))
        return True
    host.set_may_ask(3, hook)

    class Quick(Owner):
        verb = VERB

        def handle(self, request):
            time.sleep(rnd.uniform(0, 0.004))
            return {"ok": True}
    host.register_owner(Quick())
    futs, calls, lock = [], Counter(), threading.Lock()
    biggest = [0]
    stop = threading.Event()

    def asker(k):
        i = 0
        while not stop.is_set():
            i += 1
            stamp = "harness:slowish" if rnd.random() < 0.1 else f"harness:a{k}"
            dl = to_ms(utc_now() + timedelta(milliseconds=rnd.choice([1, 5, 20, 80, 400])))
            f = host.request(stamp, rnd.choice([VERB, VERB, "no_such_verb"]), {},
                             request_id=f"q{k}-{i}", deadline=dl)
            key = (k, i)
            f.add_done_callback(lambda _f, key=key: calls.__setitem__(key, calls[key] + 1))
            with lock:
                futs.append((key, f))
            biggest[0] = max(biggest[0], len(host._arrivals))
    threads = [threading.Thread(target=asker, args=(k,), daemon=True) for k in range(8)]
    for th in threads:
        th.start()
    time.sleep(rnd.uniform(1.0, 2.0))
    host.close()
    stop.set()
    for th in threads:
        th.join(15)
    assert wait_for(lambda: not host._thread.is_alive(), LIVENESS_S)
    unresolved = sum(1 for _, f in futs if not f.done())
    twice = sum(1 for c in calls.values() if c > 1)
    return dict(seed=seed, futures=len(futs), unresolved=unresolved, twice=twice,
                arrivals_left=len(host._arrivals), most_arrivals=biggest[0],
                kinds=Counter((f.result().outcome, f.result().reason) for _, f in futs
                              if f.done()).most_common(4))


@pytest.mark.parametrize("seed", range(5))
def test_stamps_never_leak_and_every_future_ends_once_under_random_load(seed, errors):
    r = _fuzz_once(seed)
    print("\n", r)
    assert r["unresolved"] == 0 and r["twice"] == 0, r
    assert r["arrivals_left"] == 0, r
    # bound: JOBS_MAX queued + one blocked hand-off per asker thread (8) + the job being run (1)
    assert r["most_arrivals"] <= RequestHost.JOBS_MAX + 8 + 1, r
    assert errors.texts() == [], errors.texts()


def _wake_lateness(stop, overshoot_ms):
    """The control of a latency measured on a loaded machine: how late a thread that only sleeps
    5 ms wakes, each time, while the test runs."""
    while not stop.is_set():
        t = time.perf_counter()
        time.sleep(0.005)
        overshoot_ms.append((time.perf_counter() - t - 0.005) * 1e3)


def test_endings_are_not_delayed_by_the_held_sweep_when_the_queue_has_room():
    """The sweep is held only by an arrival not yet run. With room in the hand-off queue no
    arrival waits long, so an ending should resolve within the poll (LOOK_S, 50 ms) plus
    scheduling of its d. Measures how late each timeout(taken) / not-delivered resolves on the
    real clock, under 6 askers and the machine's own load, and bounds the 99th percentile by 500 ms
    plus five times the 99th percentile of how late a plain sleeping thread woke meanwhile."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    owner = TOwner(mode="hang")
    host.register_owner(owner)
    late, jitter = [], []
    lock = threading.Lock()
    stop = threading.Event()

    def asker(k):
        i = 0
        while not stop.is_set():
            i += 1
            d = to_ms(utc_now() + timedelta(milliseconds=random.choice([20, 60, 150])))
            f = host.request(f"harness:a{k}", VERB, {}, request_id=f"l{k}-{i}", deadline=d)

            def done(fut, d=d):
                with lock:
                    late.append((utc_now() - d).total_seconds() * 1e3)
            f.add_done_callback(done)
            time.sleep(0.005)
    threads = [threading.Thread(target=asker, args=(k,), daemon=True) for k in range(6)]
    threads.append(threading.Thread(target=_wake_lateness, args=(stop, jitter), daemon=True))
    for th in threads:
        th.start()
    time.sleep(3)
    stop.set()
    for th in threads:
        th.join(5)
    time.sleep(0.5)
    owner.release.set()
    host.close()
    late.sort()
    n = len(late)
    p50, p99, worst = late[n // 2], late[int(n * 0.99)], late[-1]
    control = sorted(jitter)[int(len(jitter) * 0.99)]
    print(f"\n{n} endings; lateness after d: p50 {p50:.1f} ms, p99 {p99:.1f} ms, worst {worst:.1f} ms; "
          f"a sleeping thread woke up to {control:.1f} ms late (p99)")
    assert n > 100
    assert min(late) >= 0, "an ending resolved before its deadline"
    bounded_by_control(p99, control, 500.0)


# ============================================================================================= #
# 6. Ordering under load: the order the owner is written vs the order of the arrival stamps
# ============================================================================================= #
def test_order_written_to_the_owner_vs_arrival_stamps_under_a_full_queue():
    """REQ-REQREP-OWNER-QUEUE: requests are written to an owner 'in arrival order'; an
    arrival is the stamp taken before the wait for room. 24 askers arrive 4 ms apart while the
    hand-off queue is full; measure inversions between the stamp order and the handled order."""
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main")
    host.set_may_ask(2, lambda s, v, verified: True)
    go = threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            assert go.wait(LONG)
        return True
    host.set_may_ask(3, hook)
    order = []

    class Rec(Owner):
        verb = VERB

        def handle(self, request):
            order.append(request.payload["seq"])
            return {"ok": True}
    host.register_owner(Rec())
    deadline = to_ms(utc_now() + timedelta(seconds=120))
    host.request("harness:slow", "other_verb", {}, request_id="slow", deadline=deadline)

    def filler():
        for i in range(RequestHost.JOBS_MAX + 50):
            host.request("harness:fill", "no_such_verb", {}, request_id=f"x{i}", deadline=deadline)
    ft = threading.Thread(target=filler, daemon=True)
    ft.start()
    assert wait_for(lambda: host._jobs.full(), 30)
    stamps = {}

    def ask(seq):
        stamps[seq] = time.perf_counter()
        host.request(f"harness:s{seq}", VERB, {"seq": seq}, request_id=f"s{seq}",
                     deadline=deadline)
    askers = []
    for seq in range(24):
        th = threading.Thread(target=ask, args=(seq,), daemon=True)
        th.start()
        askers.append(th)
        time.sleep(0.004)
    go.set()
    for th in askers:
        th.join(30)
    ft.join(30)
    assert wait_for(lambda: len(order) == 24, 30), order
    host.close()
    inv = [(a, b, (stamps[b] - stamps[a]) * 1e3) for i, a in enumerate(order)
           for b in order[i + 1:] if stamps[b] < stamps[a]]
    worst = max((gap for *_, gap in inv), default=0.0)
    print(f"\nhandled order {order}\ninversions {len(inv)}; largest stamp gap inverted "
          f"{worst:.1f} ms")
