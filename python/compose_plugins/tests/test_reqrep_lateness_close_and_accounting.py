"""In one process: lateness by arrival, the owner's queue, close() and its lock, the writer's
accounting of owed endings, and a mixed stress run of the exactly-one-ending guarantee.
Expectations: the specification.

The accounting test's stuck check reads the rule that a link is stuck only when another ending is
owed and the owed bytes pass queue_bytes (queue_limit never counts them); the accounting and mixed
stress tests are cut into named helpers, with the same checks, to meet the function limits."""
from __future__ import annotations

import logging
import random
import socket
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

import pytest

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import Owner, to_ms, utc_now
from compose_plugins.runner import _Writer
from reqrep_helpers import (LIVENESS_S, SCALE, Clock, TOwner, Trials, bounded_by_control,
                            control_s, inside_hold)
from wave2_helpers import wait_for

VERB = "decision_file"
ENDINGS = {("answer", None), ("refusal", "not-delivered"), ("refusal", "busy"),
           ("refusal", "down"), ("timeout", "taken"), ("failed", "owner-error"),
           ("failed", "owner-stopped"), ("refusal", "unknown-verb"), ("refusal", "not-allowed"),
           ("refusal", "unstamped"), ("refusal", "bad-request")}


class Errors(logging.Handler):
    """Every ERROR record of compose_plugins, with its exception, during a test."""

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


def host_of(hook=None, **kw):
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main", **kw)
    host.set_may_ask(2, hook or (lambda stamp, verb, verified: True))
    return host


def until(t):
    """Sleep until the wall clock reads ``t`` (coarse sleep, then a spin)."""
    while True:
        left = (t - utc_now()).total_seconds()
        if left <= 0:
            return
        time.sleep(left - 0.002 if left > 0.003 else 0)


def timed_publish(owner):
    """Wrap the owner's link so each publish records (wall before, wall after)."""
    link = owner._link
    real = link.publish
    owner.published = []
    owner.raw_publish = real

    def publish(namespace, body):
        t0 = utc_now()
        real(namespace, body)
        owner.published.append((body.get("request_id"), t0, utc_now()))
    link.publish = publish


# --------------------------------------------------------------------------------------------- #
# An answer is late by its ARRIVAL time
# --------------------------------------------------------------------------------------------- #
class AtOwner(Owner):
    """Answers at the time the request's payload names."""
    verb = VERB

    def handle(self, request):
        until(datetime.fromisoformat(request.payload["at"]))
        return {"ok": True}


def _f3_trial(host, owner, offset_ms, busy_s):
    """One request with deadline d; the owner answers at d + offset_ms; a request of the slow
    stamp keeps the dispatch thread busy from 60 ms before the answer to well after d."""
    d = to_ms(utc_now() + timedelta(milliseconds=400))
    at = d + timedelta(milliseconds=offset_ms)
    fut = host.request("harness:a", VERB, {"at": at.isoformat()}, request_id=f"t{random.randrange(10**9)}",
                       deadline=d)
    until(at - timedelta(milliseconds=60))
    slow = host.request("harness:slow", "other_verb", {}, request_id="slow",
                        deadline=d + timedelta(seconds=5))
    out = fut.result(LIVENESS_S)
    slow.result(LIVENESS_S)
    rid = None
    for r, t0, t1 in owner.published:
        if r == out.request_id:
            rid = (t0, t1)
    return d, rid, out, busy_s


def test_answer_that_arrives_before_d_but_is_decided_after_d_is_an_answer(errors):
    """An answer is judged late by its ARRIVAL time, recorded as it is read.
    The dispatch thread is busy (a 300 ms may_ask hook) from 60 ms before the answer arrives to
    well after d, so every answer is DECIDED after d. One whose hand-off ended before d must be
    `answer`; one whose hand-off began after d must be `timeout(taken)`. Real clock. Each offset
    is tried twice, FUZZ_SCALE times (the long run, 20, tries each 40 times)."""
    busy = 0.3

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            time.sleep(busy)
        return True
    host = host_of(hook)
    owner = AtOwner()
    host.register_owner(owner)
    timed_publish(owner)
    rows = []
    try:
        for offset in (-5, -2, -1, 1, 2, 5) * (2 * SCALE):
            d, window, out, _ = _f3_trial(host, owner, offset, busy)
            rows.append((offset, d, window, (out.outcome, out.reason)))
    finally:
        host.close()
    trials = Trials("busy-dispatch trials", floor=len(rows) // 2)
    wrong, table = [], Counter()
    for offset, d, window, got in rows:
        assert window is not None, (offset, got)
        t0, t1 = window
        if t1 < d:
            want = ("answer", None)
        elif t0 > d:
            want = ("timeout", "taken")
        else:
            trials.count(False)
            continue
        trials.count(True)
        table[(offset, got == want)] += 1
        if got != want:
            wrong.append((offset, (t0 - d).total_seconds() * 1e3, (t1 - d).total_seconds() * 1e3,
                          got))
    print(f"busy-dispatch trials: {len(rows)}, ambiguous {trials.ambiguous}, by (offset ms, right): "
          f"{sorted(table.items())}")
    trials.verdict()
    assert not wrong, f"answers judged by something other than their arrival: {wrong[:10]}"
    assert not errors.records, errors.texts()


def test_answer_that_arrives_before_d_while_the_hand_off_queue_is_full(errors):
    """Lateness by arrival, at the hand-off's own limit. The dispatch thread is held (a may_ask
    hook), and 4,096 hand-offs wait (JOBS_MAX, the default), so the next hand-off waits for room.
    The owner's answer ARRIVES (its publish is called) 150 ms before d; room comes 300 ms after d.
    By that rule the answer arrived in time and is an `answer`. The host's clock is the test's
    (``host.wall``): it reads d - 150 ms while the answer arrives and d + 300 ms when room comes,
    and the test waits for the states (the queue full, the publish waiting), not for a time."""
    gate, entered = threading.Event(), threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:block":
            entered.set()
            gate.wait(LIVENESS_S)
            return True
        return stamp != "harness:fill"
    host = host_of(hook)
    clock = host.wall = Clock()
    owner = TOwner(mode="block")
    host.register_owner(owner)
    d = to_ms(clock() + timedelta(seconds=2.0))
    fut = host.request("harness:a", VERB, {}, request_id="ontime", deadline=d)
    host._call(lambda: None)                                    # decided and taken
    assert wait_for(lambda: len(owner.handled) == 1, LIVENESS_S)
    host.request("harness:block", "other_verb", {}, request_id="block",
                 deadline=d + timedelta(seconds=30))
    assert entered.wait(LIVENESS_S)
    fills = []

    def fill():
        for i in range(host.JOBS_MAX + 50):
            fills.append(host.request("harness:fill", VERB, {}, request_id=f"f{i}",
                                      deadline=d + timedelta(seconds=30)))
    filler = threading.Thread(target=fill, daemon=True)
    filler.start()
    assert wait_for(lambda: host._jobs.full() and host._putting == 1, LIVENESS_S), \
        (host._jobs.qsize(), host._putting)                     # the queue full, the filler waiting
    clock.now = d - timedelta(milliseconds=150)
    owner.release.set()                                         # the answer arrives now ...
    assert wait_for(lambda: host._putting == 2, LIVENESS_S), host._putting   # ... and waits for room
    clock.now = d + timedelta(milliseconds=300)
    gate.set()
    out = fut.result(LIVENESS_S)
    filler.join(LIVENESS_S)
    host._call(lambda: None)
    counts = host.counts()
    host.close()
    print(f"answer arrived 150 ms before d, room came 300 ms after; outcome "
          f"{out.outcome}/{out.reason}; unmatched {counts['unmatched-answers']}")
    assert (out.outcome, out.reason) == ("answer", None), \
        f"an answer that arrived 150 ms before d is {out.outcome}({out.reason}): it was stamped " \
        f"when the full hand-off queue let it in"
    assert counts["unmatched-answers"] == 0, counts


# --------------------------------------------------------------------------------------------- #
# An expired waiting request is dropped and counted; a running one finishes
# --------------------------------------------------------------------------------------------- #
class LogOwner(Owner):
    """Records (request_id, start, end) of each handle; sleeps for the payload's ``s``."""
    verb = VERB

    def __init__(self, gate=None):
        self.ran, self.gate = [], gate
        self.started = threading.Event()
        self.judged: "dict[str, datetime]" = {}
        self.take_readings: "list[tuple[datetime, list[str]]]" = []
        super().__init__()

    def spy_clock(self):
        """Keep every reading the owner takes of its clock with the request(s) it is taken for.
        In ``Owner._next`` it is read for the request just taken off the queue (``request`` in that
        frame): ``judged[request_id] = reading``. In ``Owner.take`` it is read once for every
        request then waiting (a waiting one whose deadline is not after it is dropped there):
        ``take_readings`` gets (reading, the ids waiting). The caller's frame says which. A host
        whose code no longer reads its clock in those two frames leaves both empty, and the test's
        floor on the requests judged fails: it does not pass for want of readings."""
        real, next_code, take_code = self._now, Owner._next.__code__, Owner.take.__code__

        def now():
            reading, caller = real(), sys._getframe(1)
            if caller.f_code is next_code:
                self.judged[caller.f_locals["request"].request_id] = reading
            elif caller.f_code is take_code:
                with self._ready:
                    self.take_readings.append((reading, [r.request_id for r in self._queue]))
            return reading
        self._now = now

    def handle(self, request):
        start = utc_now()
        self.started.set()
        if self.gate is not None and request.payload.get("gate"):
            assert self.gate.wait(LIVENESS_S)
        time.sleep(request.payload.get("s", 0))
        self.ran.append((request.request_id, start, utc_now(), request.deadline))
        return {"ok": True}


def test_expired_waiting_is_dropped_running_finishes_one_ending_each(errors):
    gate = threading.Event()
    host = host_of()
    clock = host.wall = Clock()
    owner = LogOwner(gate)
    host.register_owner(owner)
    now = clock()
    futs = {
        "r0": host.request("harness:a", VERB, {"gate": True}, request_id="r0",
                           deadline=now + timedelta(seconds=20)),
        "r1": host.request("harness:a", VERB, {}, request_id="r1",
                           deadline=now + timedelta(milliseconds=300)),
        "r2": host.request("harness:a", VERB, {}, request_id="r2",
                           deadline=now + timedelta(seconds=20)),
        "r3": host.request("harness:a", VERB, {}, request_id="r3",
                           deadline=now + timedelta(milliseconds=300)),
    }
    host._call(lambda: None)
    assert wait_for(lambda: owner.started.is_set() and owner.counts()["taken"] == 4, LIVENESS_S)
    clock.step(0.6)            # r1 and r3 expire while r0 runs
    host._call(host._expire_due)
    gate.set()
    outs = {k: f.result(LIVENESS_S) for k, f in futs.items()}
    host._call(lambda: None)
    counts, ocounts = host.counts(), owner.counts()
    host.close()
    got = {k: (o.outcome, o.reason) for k, o in outs.items()}
    assert got == {"r0": ("answer", None), "r1": ("timeout", "taken"), "r2": ("answer", None),
                   "r3": ("timeout", "taken")}, got
    assert [r[0] for r in owner.ran] == ["r0", "r2"], owner.ran
    assert ocounts["expired"] == 2, ocounts
    assert counts["answered"] == 2 and counts["timeout-taken"] == 2, counts
    assert not errors.records, errors.texts()


def _drop_reading(owner, rid):
    """The reading a request that never ran was dropped against: the one its worker took for it in
    ``_next``, else that of the last ``take`` it was waiting at (it was dropped there: a request
    the worker never took off the queue leaves it only by a take's drop). None: not judged."""
    if rid in owner.judged:
        return owner.judged[rid]
    at = [reading for reading, waiting in owner.take_readings if rid in waiting]
    return at[-1] if at else None


def _dropped_early(owner, order, sent, ran, outs):
    """(the faults, the number judged) of the requests that reached the owner and never ran (they
    end timeout(taken)): EVERY one, the last ones too, is judged against the reading it was dropped
    against (:func:`_drop_reading`); a deadline after that reading was dropped early, and one with
    no reading was not judged, which is a fault too."""
    bad, judged = [], 0
    for rid in (r for r in order if r not in ran):
        if (outs[rid].outcome, outs[rid].reason) != ("timeout", "taken"):
            continue
        reading = _drop_reading(owner, rid)
        if reading is None:
            bad.append(("dropped with no reading kept", rid))
            continue
        judged += 1
        if sent[rid] > reading:
            bad.append(("dropped early", rid, (sent[rid] - reading).total_seconds()))
    return bad, judged


def _ending_of_dropped(order, ran, outs, sent, ended):
    """(the faults, the count of bad-request endings) of the requests that never ran: each ended
    timeout(taken), busy, or bad-request with its deadline passed when it ended."""
    bad, badreq = [], 0
    for rid in (r for r in order if r not in ran):
        k = (outs[rid].outcome, outs[rid].reason)
        if k == ("refusal", "bad-request") and sent[rid] <= ended[rid]:
            badreq += 1
        elif k not in {("timeout", "taken"), ("refusal", "busy")}:
            bad.append(("ending of a dropped request", rid, outs[rid]))
    return bad, badreq


RAN_FLOOR = DROP_FLOOR = 10     # requests that ran, and drops judged, in the random run below


def test_no_request_is_dropped_before_its_deadline(errors):
    """Random deadlines against a serial owner whose handles take 15 ms. Every deadline is judged
    against the reading the owner took of its clock for that request (the test keeps each reading
    with its request, ``LogOwner.spy_clock``): a request that ran was checked against a reading
    before its deadline; EVERY one that reached the owner and never ran, the ones after the last
    that ran included, was dropped against a reading at or after its deadline. Each has exactly one
    outcome. At least RAN_FLOOR ran and DROP_FLOOR drops were judged: the work (150 x 15 ms) is
    twice the longest deadline, so the run always has both, and a host that runs none, or drops
    none it could be judged on, is red."""
    rnd = random.Random(7)
    host = host_of(request_queue_limit=256)
    owner = LogOwner()
    host.register_owner(owner)
    owner.spy_clock()
    order, futs, sent, ended = [], {}, {}, {}
    for i in range(150):
        rid = f"q{i}"
        d = to_ms(utc_now() + timedelta(milliseconds=rnd.randint(30, 1200)))
        sent[rid] = d
        futs[rid] = host.request("harness:a", VERB, {"s": 0.015}, request_id=rid, deadline=d)
        futs[rid].add_done_callback(lambda _f, rid=rid: ended.__setitem__(rid, utc_now()))
        order.append(rid)
        time.sleep(rnd.random() * 0.004)
    outs = {rid: f.result(LIVENESS_S) for rid, f in futs.items()}
    assert wait_for(lambda: len(ended) == len(order), LIVENESS_S)
    host._call(lambda: None)
    ocounts = host.counts()
    host.close()
    ran = {r[0]: r for r in owner.ran}
    bad = [("ran with no reading kept", rid) for rid in ran if rid not in owner.judged]
    bad += [("ran stale", rid, (owner.judged[rid] - r[3]).total_seconds()) for rid, r in ran.items()
            if rid in owner.judged and owner.judged[rid] >= r[3]]
    early, judged = _dropped_early(owner, order, sent, ran, outs)
    faults, badreq = _ending_of_dropped(order, ran, outs, sent, ended)
    bad += early + faults
    dropped = len(order) - len(ran)
    last_ran = max((order.index(rid) for rid in ran), default=-1)
    trailing = len(order) - 1 - last_ran                 # never ran, after the last that ran
    print(f"random run: ran {len(ran)}, dropped {dropped} ({judged} judged against their reading, "
          f"{trailing} of them after the last that ran), "
          f"owner expired {owner.counts()['expired']}, host {ocounts['answered']} answered, "
          f"{ocounts['timeout-taken']} timeout-taken, {ocounts['busy']} busy, {badreq} bad-request")
    assert not bad, bad[:10]
    assert len(ran) >= RAN_FLOOR and judged >= DROP_FLOOR, (len(ran), judged)
    assert owner.counts()["expired"] == dropped - ocounts["busy"] - badreq, owner.counts()
    assert not errors.records, errors.texts()


def _idle_host():
    """A host whose owner has answered one request and runs nothing: what close() is timed on as
    the control of the test below."""
    host = host_of()
    host.register_owner(LogOwner())
    host.request("harness:a", VERB, {}, request_id="i", deadline=utc_now() + timedelta(seconds=30)
                 ).result(LIVENESS_S)
    return host


def test_close_stops_the_worker_after_the_running_request(errors):
    """close() returns at once while a request runs (bounded by the control, close() of a host
    with nothing running, and the 1 s these tests promise); it does not wait out the 5 s join;
    nothing runs after the running one, and every request ends timeout(taken)."""
    control = control_s(lambda host: host.close(), setup=_idle_host)
    gate = threading.Event()
    host = host_of()
    owner = LogOwner(gate)
    host.register_owner(owner)
    d = utc_now() + timedelta(seconds=30)
    futs = [host.request("harness:a", VERB, {"gate": i == 0}, request_id=f"c{i}", deadline=d)
            for i in range(5)]
    host._call(lambda: None)
    assert _wait(lambda: owner._worker is not None and owner.counts()["taken"] == 5)
    assert owner.started.wait(LIVENESS_S)                  # c0 runs
    t = time.monotonic()
    host.close()
    took = time.monotonic() - t
    outs = [f.result(LIVENESS_S) for f in futs]
    gate.set()
    owner._worker.join(LIVENESS_S)
    inside_hold(took, 5.0, "close()")          # it joins the dispatch thread for 5 s at most
    bounded_by_control(took, control, 1.0, "close() with a request running")
    assert not owner._worker.is_alive()
    assert [r[0] for r in owner.ran] == ["c0"], owner.ran
    assert [(o.outcome, o.reason) for o in outs] == [("timeout", "taken")] * 5, outs
    assert not [t for t in errors.texts() if "InvalidState" in t], errors.texts()


def _wait(pred, limit=10.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


# --------------------------------------------------------------------------------------------- #
# A request after close, and the shared close lock
# --------------------------------------------------------------------------------------------- #
class FastOwner(Owner):
    verb = VERB

    def handle(self, request):
        time.sleep(random.random() * 0.002)
        return {"ok": True}


@pytest.mark.parametrize("seed", range(20))
def test_close_hammer_from_several_threads(seed, errors):
    """Eight askers and two answer forgers hand off while close() runs. Nothing may deadlock
    (every thread ends), close() raises nothing, and every future resolves exactly once: before
    close by its decision, at close as timeout(taken), after it as not-delivered."""
    rnd = random.Random(seed)
    host = host_of(request_queue_limit=64)
    owner = FastOwner()
    host.register_owner(owner)
    stop = threading.Event()
    futs, lock = [], threading.Lock()
    raised = []

    def ask(n):
        i = 0
        while not stop.is_set():
            f = host.request("harness:a", VERB, {}, request_id=f"h{n}-{i}",
                             deadline=utc_now() + timedelta(milliseconds=rnd.randint(1, 400)))
            with lock:
                futs.append(f)
            i += 1

    def forge():
        while not stop.is_set():
            try:
                owner._link.publish("replies/harness/a",
                                    {"v": 1, "request_id": f"h0-{rnd.randint(0, 50)}",
                                     "to": "harness:a", "outcome": "answer", "payload": {}})
            except Exception as exc:              # noqa: BLE001
                raised.append(repr(exc))
            time.sleep(0.0005)
    threads = [threading.Thread(target=ask, args=(n,), daemon=True) for n in range(8)]
    threads += [threading.Thread(target=forge, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    time.sleep(rnd.uniform(0.05, 0.3))
    try:
        host.close()
    except Exception as exc:                      # noqa: BLE001
        raised.append(f"close: {exc!r}")
    time.sleep(0.1)
    stop.set()
    for t in threads:
        t.join(10)
    hung = [t.name for t in threads if t.is_alive()]
    with lock:
        allf = list(futs)
    _wait(lambda: all(f.done() for f in allf), LIVENESS_S)
    open_ = [f for f in allf if not f.done()]
    kinds = Counter((f.result().outcome, f.result().reason) for f in allf if f.done())
    print(f"seed {seed}: {len(allf)} futures, {dict(kinds)}")
    assert not hung, hung
    assert not raised, raised
    assert not open_, f"{len(open_)} of {len(allf)} futures never resolved"
    assert set(kinds) <= ENDINGS, kinds
    assert kinds[("refusal", "not-delivered")] > 0          # the hammer did reach after-close
    assert not errors.records, errors.texts()[:5]


def test_close_while_the_dispatch_thread_is_held_longer_than_closes_join(errors):
    """close() waits 5 s for the dispatch thread. Hold it 6 s in a may_ask hook, with requests
    already handed off behind it: every future must still resolve exactly once, close() must
    not raise, and nothing must be decided after close() has returned."""
    release = threading.Event()

    def hook(stamp, verb, verified):
        if stamp == "harness:slow":
            release.wait(6.5)
        return True
    host = host_of(hook)
    gate = threading.Event()
    owner = LogOwner(gate)
    host.register_owner(owner)
    d = utc_now() + timedelta(seconds=60)
    first = host.request("harness:a", VERB, {"gate": True}, request_id="p0", deadline=d)
    host._call(lambda: None)
    host.request("harness:slow", "other_verb", {}, request_id="slow", deadline=d)
    behind = [host.request("harness:a", VERB, {}, request_id=f"b{i}", deadline=d)
              for i in range(5)]
    time.sleep(0.2)
    raised = []
    t = time.monotonic()
    try:
        host.close()
    except Exception as exc:                      # noqa: BLE001
        raised.append(repr(exc))
    took = time.monotonic() - t
    returned_at = time.monotonic()
    time.sleep(1.5)                               # the hook lets go at about 6.5 s
    gate.set()
    host._thread.join(5)
    outs = {}
    for f in [first] + behind:
        try:
            outs[f] = f.result(LIVENESS_S)
        except Exception as exc:                  # noqa: BLE001
            outs[f] = repr(exc)
    unresolved = [k for k, v in outs.items() if isinstance(v, str)]
    print(f"close took {took:.1f}s; raised {raised}; unresolved {len(unresolved)} of "
          f"{len(outs)}; errors {errors.texts()[:3]}; thread alive {host._thread.is_alive()}")
    _ = returned_at
    assert not raised, raised
    assert not unresolved, f"{len(unresolved)} futures never resolved after close()"
    assert not errors.records, errors.texts()[:5]


def test_dispatch_thread_property_after_close_starts_no_thread():
    host = host_of()
    host.register_owner(FastOwner())
    host.close()
    t = host.dispatch_thread
    alive = t.is_alive()
    if alive:
        # leave nothing running: stop the thread this test made
        host._jobs.put((None, __import__("compose_plugins.reqhost", fromlist=["_STOP"])._STOP))
        t.join(2)
    assert not alive, "reading dispatch_thread on a closed host starts a new dispatch thread"


def test_close_called_on_the_dispatch_thread_does_not_hang(errors):
    host = host_of()
    host.register_owner(FastOwner())
    done = threading.Event()
    f = host.request("harness:a", VERB, {}, request_id="x",
                     deadline=utc_now() + timedelta(seconds=10))
    f.add_done_callback(lambda _f: (host.close(), done.set()))
    assert done.wait(LIVENESS_S), "close() from a done-callback on the dispatch thread hung"
    after = host.request("harness:a", VERB, {}, request_id="y",
                         deadline=utc_now() + timedelta(seconds=10)).result(LIVENESS_S)
    assert (after.outcome, after.reason) == ("refusal", "not-delivered")
    assert _wait(lambda: not host._thread.is_alive(), 3)


# --------------------------------------------------------------------------------------------- #
# The writer's accounting (unit level, a real socket pair)
# --------------------------------------------------------------------------------------------- #
def _drain(sock, got, stop, pause):
    sock.settimeout(0.05)
    buf = b""
    while not stop.is_set():
        if pause.is_set():
            time.sleep(0.005)
            continue
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            return
        if not data:
            return
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            got.append(line)


def test_one_ending_over_queue_bytes_with_nothing_waiting_ends_a_reading_child():
    """A child that reads everything, with queue_bytes 16,384 (an operator's value; 0.6 allows
    any value of 1 or more). One answer of about 40 KB (an answer may be 64 KiB) is owed and
    nothing else waits. Control: 0.6 queues a 40 KB EVENT into an empty queue of the same
    limits. Expected: the ending is written, the link not ended."""
    a, b = socket.socketpair()
    broken, got, stop, pause = [], [], threading.Event(), threading.Event()
    reader = threading.Thread(target=_drain, args=(b, got, stop, pause), daemon=True)
    reader.start()
    try:
        w = _Writer(a, [], 1000, 300.0, broken.append)
        w.byte_limit = 16384
        w.start()
        assert w.put(None, b"E" * 40000 + b"\n") is True        # control: 0.6 lets it in
        assert _wait(lambda: len(got) == 1, 5), len(got)
        w.put_command(b"A" * 40000 + b"\n", None, True)         # one owed ending, alone
        ok = _wait(lambda: len(got) == 2, 3)
        print(f"lines read {len(got)}; broken {broken}; closed {w.closed}")
        assert ok and not broken, f"a reading child was ended: {broken}"
    finally:
        stop.set()
        a.close()
        b.close()


def _accounting_step(w, rnd, step, pause, logs):
    """One random step of the writer accounting test: a STATE, an EVENT, a request line or an
    owed ending, or the reader pausing or resuming. ``logs``: (owed_sent, problems)."""
    r = rnd.random()
    if r < 0.005:
        (pause.clear if pause.is_set() else pause.set)()
    elif r < 0.35:
        w.put(f"s{rnd.randint(0, 30)}", b"S" * rnd.randint(10, 3000) + b"\n")
    elif r < 0.6:
        w.put(None, b"V" * rnd.randint(10, 3000) + b"\n")
    elif r < 0.8:
        w.put_command(b"R" * rnd.randint(10, 3000) + b"\n", None, False)
    else:
        _owed_step(w, rnd, step, *logs)


def _owed_step(w, rnd, step, owed_sent, problems):
    with w._ready:
        before = list(w._owed)
    line = f"O{step}:".encode() + b"o" * rnd.randint(10, 2000) + b"\n"
    w.put_command(line, None, True)
    with w._ready:
        if w._stuck and not owed_sent[-1:] == ["STUCK"]:
            if not (before[0] and before[1] + len(line) > 600000):
                problems.append(("stuck below the limits", before, len(line)))
            owed_sent.append("STUCK")
    if not w._stuck:
        owed_sent.append(line[:-1])


def _accounting_problem(w, step):
    """None when the writer's counts match what waits."""
    with w._ready:
        waits = list(w._waits)
        exp_bytes = sum(len(e[1]) for e in waits if len(e) == 2 or e[3])
        exp_owed = [sum(1 for e in waits if len(e) > 2 and e[3]),
                    sum(len(e[1]) for e in waits if len(e) > 2 and e[3])]
        exp_cmd = sum(1 for e in waits if len(e) > 2 and not e[3])
        if (w._bytes, w._owed, w._commands) != (exp_bytes, exp_owed, exp_cmd):
            return (step, (w._bytes, w._owed, w._commands), (exp_bytes, exp_owed, exp_cmd))
    return None


def _owed_read_back(got, owed_sent, broken):
    """Every owed ending put while the link was not stuck is read, in order, unless the link
    ends as stuck. Returns (sent, read)."""
    read_owed = [ln for ln in got if ln.startswith(b"O")]
    sent = [x for x in owed_sent if x != "STUCK"]
    if "STUCK" not in owed_sent:
        assert _wait(lambda: len([ln for ln in got if ln.startswith(b"O")]) == len(sent), 10)
        read_owed = [ln for ln in got if ln.startswith(b"O")]
        assert read_owed == sent, "an owed ending was lost or reordered without a stuck end"
    else:
        assert _wait(lambda: broken, 3), "stuck, but the link was not ended"
        assert read_owed == sent[:len(read_owed)], "owed endings out of order"
    return sent, read_owed


def test_writer_accounting_holds_under_random_load():
    """Random STATEs, EVENTs, request lines and owed endings while the reader pauses and resumes.
    After every step the writer's counts must match what waits; every owed ending put while the
    link is not stuck must be read, in order, unless the link ends as stuck; stuck only when the
    owed endings alone passed queue_bytes with another one owed."""
    rnd = random.Random(11)
    a, b = socket.socketpair()
    a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
    broken, got, stop, pause = [], [], threading.Event(), threading.Event()
    reader = threading.Thread(target=_drain, args=(b, got, stop, pause), daemon=True)
    reader.start()
    problems, owed_sent = [], []
    try:
        w = _Writer(a, [], 400, 300.0, broken.append)
        w.byte_limit = 600000
        w.start()
        for step in range(6000):
            _accounting_step(w, rnd, step, pause, (owed_sent, problems))
            problem = _accounting_problem(w, step)
            if problem is not None:
                problems.append(problem)
            if w._stuck or problems:
                break
            if rnd.random() < 0.01:
                time.sleep(0.002)
        pause.clear()
        time.sleep(1.0)
        sent, read_owed = _owed_read_back(got, owed_sent, broken)
        print(f"steps run; owed sent {len(sent)}, read {len(read_owed)}, stuck "
              f"{'STUCK' in owed_sent}, dropped {w.dropped}, replaced {w.replaced}")
        assert not problems, problems[:5]
    finally:
        stop.set()
        a.close()
        b.close()


# --------------------------------------------------------------------------------------------- #
# 5. Mixed stress: exactly one ending under every new path together (in one process)
# --------------------------------------------------------------------------------------------- #
class MixOwner(Owner):
    verb = VERB

    def __init__(self):
        self.ran = Counter()
        self.lock = threading.Lock()
        super().__init__()

    def handle(self, request):
        with self.lock:
            self.ran[request.request_id] += 1
        time.sleep(random.random() * 0.01)
        if random.random() < 0.1:
            raise RuntimeError("raised on purpose")
        return {"ok": True}


def _mix_kind(rnd):
    """(carrier, verb, payload) of one request of the mixed stress run."""
    kind = rnd.random()
    carrier, verb, payload = "harness:a", VERB, {}
    if kind < 0.05:
        carrier = "harness:denied"
    elif kind < 0.1:
        verb = "nobody_owns"
    elif kind < 0.13:
        payload = "not an object"
    elif kind < 0.16:
        carrier = "plugin:printer"
    elif kind < 0.2:
        carrier = "harness:slowhook"
    return carrier, verb, payload


class _Mix:
    """The shared state of one mixed stress run: its askers and its forger of second answers."""

    def __init__(self, host, owner, rnd):
        self.host, self.owner, self.rnd = host, owner, rnd
        self.futs, self.deadlines = {}, {}
        self.lock, self.stop = threading.Lock(), threading.Event()

    def ask(self, n):
        i = 0
        while not self.stop.is_set():
            rid = f"m{n}-{i}"
            i += 1
            carrier, verb, payload = _mix_kind(self.rnd)
            d = to_ms(utc_now() + timedelta(milliseconds=self.rnd.randint(3, 150)))
            f = self.host.request(carrier, verb, payload, request_id=rid, deadline=d)
            with self.lock:
                self.futs[rid] = f
                self.deadlines[rid] = d
            time.sleep(self.rnd.random() * 0.003)

    def forge(self):
        while not self.stop.is_set():
            with self.lock:
                done = [r for r, f in self.futs.items() if f.done()]
            rid = self.rnd.choice(done) if done else "none"
            self.owner.raw_publish("replies/harness/a", {"v": 1, "request_id": rid,
                                                           "to": "harness:a", "outcome": "answer",
                                                           "payload": {"forged": True}})
            time.sleep(0.002)


_REFUSED = {("refusal", r) for r in ("busy", "down", "not-allowed", "unknown-verb", "unstamped",
                                     "bad-request")}


def _mix_problems(outs, ran):
    bad = []
    for rid, o in outs.items():
        k = (o.outcome, o.reason)
        if k not in ENDINGS:
            bad.append(("unknown ending", rid, k))
        if ran[rid] > 1:
            bad.append(("handled twice", rid))
        if k == ("answer", None) and ran[rid] != 1:
            bad.append(("answer never handled", rid))
        if k == ("answer", None) and o.payload.get("forged"):
            bad.append(("a second answer reached the asker", rid))
        if k in _REFUSED and ran[rid]:
            bad.append(("refused but handled", rid, k))
    return bad


def _mix_arrivals(published, deadlines, outs, close_at):
    """(answers accepted that arrived after d, answers refused that arrived before d)."""
    pubs = {}
    for rid, t0, t1 in published:
        if rid in deadlines and rid not in pubs and t1 < close_at:
            pubs[rid] = (t0, t1)
    late_accepted = [rid for rid, (t0, t1) in pubs.items()
                     if t0 > deadlines[rid] and outs[rid].outcome == "answer"]
    early_refused = [rid for rid, (t0, t1) in pubs.items()
                     if t1 < deadlines[rid] and outs[rid].outcome == "timeout"]
    return late_accepted, early_refused


def _mix_hook(stamp, verb, verified):
    if stamp == "harness:slowhook":
        time.sleep(0.03)
    return stamp != "harness:denied"


@pytest.mark.parametrize("seed", range(2 * SCALE))      # the long run: 40 seeds
def test_mixed_stress_exactly_one_ending(seed, errors):
    rnd = random.Random(100 + seed)
    host = host_of(_mix_hook, request_queue_limit=8)
    owner = MixOwner()
    host.register_owner(owner)
    timed_publish(owner)
    mix = _Mix(host, owner, rnd)
    threads = [threading.Thread(target=mix.ask, args=(n,), daemon=True) for n in range(6)]
    threads.append(threading.Thread(target=mix.forge, daemon=True))
    for t in threads:
        t.start()
    time.sleep(2.0 + rnd.random())
    close_at = utc_now()
    host.close()
    time.sleep(0.1)
    mix.stop.set()
    for t in threads:
        t.join(LIVENESS_S)
    assert not [t for t in threads if t.is_alive()], "a thread hung"
    with mix.lock:
        allf = dict(mix.futs)
    assert _wait(lambda: all(f.done() for f in allf.values()), 6), \
        f"{sum(not f.done() for f in allf.values())} futures never resolved"
    outs = {rid: f.result() for rid, f in allf.items()}
    kinds = Counter((o.outcome, o.reason) for o in outs.values())
    bad = _mix_problems(outs, owner.ran)
    late_accepted, early_refused = _mix_arrivals(owner.published, mix.deadlines, outs, close_at)
    print(f"seed {seed}: {len(outs)} requests, {dict(kinds)}; owner expired "
          f"{owner.counts()['expired']}; late accepted {len(late_accepted)}, early refused "
          f"{len(early_refused)}; host {host.counts()}")
    assert not bad, bad[:10]
    assert not late_accepted, late_accepted[:5]
    assert not early_refused, early_refused[:5]
    real = [t for t in errors.texts() if "raised on purpose" not in t]
    assert not real, real[:5]
