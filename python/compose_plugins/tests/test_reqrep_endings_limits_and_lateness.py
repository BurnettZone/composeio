"""Layer 1's in-host core (contract 0.7): owed endings and the link's
limits, lateness by arrival, close() and the dispatch thread, the in-process stamp, and the weight
of a control frame. Each test was red on an earlier build that broke its rule. More tests of the
same are ``test_reqrep_outcome_guarantee.py`` and ``test_reqrep_child_crashes_and_floods.py``.
"""
from __future__ import annotations

import socket
import threading
import time
from datetime import timedelta

from composebus.bus import ComposeIOBus
from compose_plugins import reqhost
from compose_plugins.reqhost import RequestHost
from compose_plugins.requests import Owner, utc_now
from compose_plugins.runner import SubprocessPlugin, _Writer

from reqrep_helpers import LIVENESS_S, LONG, VERB, Bench, Clock, TOwner, bounded_by_control, control_s
from wave2_helpers import wait_for


def _host(**kw):
    host = RequestHost(ComposeIOBus(bus_id="bus-main"), name="main", **kw)
    host.set_may_ask(2, lambda stamp, verb, verified: True)
    return host


# ---- endings owed to a child count in queue_bytes only ---------------------------------------- #
def test_owed_endings_count_in_queue_bytes_only_and_past_it_the_link_is_stuck():
    """An ending owed to
    a child counts in queue_bytes (the harm is memory) and NEVER in queue_limit, which keeps
    its 0.6 meaning for ordinary lines; a request line counts in neither (its bound is the pending limits).
    Past queue_bytes the link ends as PHOST-R-STUCK does, the queue emptied at once, and the end
    text names the limit that fired. One ending larger than queue_bytes may enter when no other
    ending is owed, as 0.6's put lets one line into an empty queue."""
    host_end, child_end = socket.socketpair()
    broken = []
    try:
        w = _Writer(host_end, [], 3, 300.0, broken.append)
        for _ in range(10):                           # request lines: outside the link limits
            w.put_command(b"r" * 100 + b"\n", None, False)
        for _ in range(50):                           # owed endings: outside queue_limit 3
            w.put_command(b"e" * 100 + b"\n", None, True)
        assert not w.closed and w._owed == [50, 5050]
        assert w.put(None, b"event\n") is True        # queue_limit is for ordinary lines
        by_bytes = _Writer(host_end, [], 1000, 300.0, broken.append)
        by_bytes.byte_limit = 1000
        by_bytes.put_command(b"e" * 499 + b"\n", None, True)
        assert by_bytes.put(None, b"v" * 600 + b"\n") is False   # owed bytes fill queue_bytes
        by_bytes.put_command(b"e" * 499 + b"\n", None, True)    # exactly 1,000: allowed
        assert not by_bytes.closed
        by_bytes.put_command(b"e\n", None, True)                # two bytes over
        assert by_bytes.closed and not by_bytes._waits and by_bytes._bytes == 0
        by_bytes.start()                              # the writer thread ends the link
        by_bytes.join(5)
        assert broken == ["link broken: stuck: 1002 bytes of endings owed and not read pass "
                          "queue_bytes 1000"], broken
        alone = _Writer(host_end, [], 1000, 300.0, broken.append)
        alone.byte_limit = 100
        alone.put_command(b"a" * 400 + b"\n", None, True)       # one ending over, none owed
        assert not alone.closed
        alone.put_command(b"a\n", None, True)                   # a second, still unread
        assert alone.closed
    finally:
        host_end.close()
        child_end.close()


# ---- request() after close() --------------------------------------------------------- #
def test_a_request_after_close_is_not_delivered_at_once():
    """API-REQREP-LIBRARY ``future``: every outcome resolves it; a closed host resolves a
    request at once as refusal(not-delivered), never a future that waits forever. "At once" is
    bounded by the control, the same call on an open host (it returns as soon as it has handed
    the request on), and the 1 s these tests promise."""
    open_ = _host()
    open_.register_owner(TOwner())
    n = iter(range(3))
    control = control_s(lambda: open_.request("harness:a", VERB, {}, request_id=f"c{next(n)}",
                                              deadline=utc_now() + timedelta(seconds=30)))
    open_.close()
    host = _host()
    host.register_owner(TOwner())
    host.close()
    start = time.monotonic()
    future = host.request("harness:a", VERB, {}, request_id="after",
                          deadline=utc_now() + timedelta(seconds=30))
    bounded_by_control(time.monotonic() - start, control, 1.0, "request() on a closed host")
    assert future.done(), "the call on a closed host returned a future it had not resolved"
    out = future.result(0)
    assert (out.outcome, out.reason) == ("refusal", "not-delivered"), out
    assert host._thread is None or not host._thread.is_alive()   # no thread started for it


# ---- an answer is late by its arrival ------------------------------------------------- #
class _Late(Owner):
    """Answers 5 ms after the deadline: the clock the host reads is the test's, and this moves it there."""
    verb = VERB

    def __init__(self, clock):
        self.clock = clock
        super().__init__()

    def handle(self, request):
        self.clock.now = request.deadline + timedelta(milliseconds=5)
        return {"late": True}


def test_an_answer_arriving_5_ms_after_the_deadline_is_refused():
    """SCEN-REQREP-DEADLINE-KEPT-UNCHANGED: the ending is decided at d and no later. An owner's
    answer that arrives 5 ms after d is never ``answer``, however late the dispatch thread looks
    (an earlier build accepted 40 of 40). The host's clock is the test's (``host.wall``), which
    the owner moves to d + 5 ms, so no real time is left to beat."""
    host = _host()
    clock = host.wall = Clock()
    host.register_owner(_Late(clock))
    outs = [host.request("harness:a", VERB, {}, request_id=f"r{i}",
                         deadline=clock() + timedelta(milliseconds=150)).result(LIVENESS_S)
            for i in range(10)]
    assert wait_for(lambda: host.counts()["unmatched-answers"] == 10, LIVENESS_S), host.counts()
    host._call(lambda: None)
    counts = host.counts()
    host.close()
    assert [(o.outcome, o.reason) for o in outs] == [("timeout", "taken")] * 10, outs
    assert counts["answered"] == 0 and counts["unmatched-answers"] == 10, counts


# ---- requests and answers are judged by ARRIVAL, the dispatch thread busy --------- #
def _busy_bench():
    """A Bench whose dispatch thread the test holds: a layer-3 ``may_ask`` hook blocks for
    ``harness:slow`` until ``go`` is set. Returns (bench, entered, go)."""
    b = Bench()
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


def _hold(b, entered, deadline):
    b.request("slow", verb="other_verb", carrier="harness:slow", deadline=deadline)
    assert entered.wait(LONG)


def test_a_request_handed_off_before_its_deadline_and_decided_after_it_is_on_time():
    """A request is judged by its arrival time, stamped as it is
    handed off, never by the clock when the busy dispatch thread decides it (API-REQREP-LIBRARY
    ``refusals``: bad-request only when the deadline has passed 'when the host reads it'). It is
    queued, and ends at its deadline as any request does. Control: one handed off after its
    deadline is bad-request."""
    b, entered, go = _busy_bench()
    owner = b.owner()
    _hold(b, entered, b.clock() + timedelta(seconds=60))
    on_time = b.request("on-time", deadline=b.clock() + timedelta(seconds=1))
    b.clock.step(2.0)                                 # decided 1 s after its deadline
    late = b.request("late", deadline=b.clock() - timedelta(seconds=1))
    go.set()
    got = [(o.outcome, o.reason) for o in (on_time.result(LONG), late.result(LONG))]
    counts = b.host.counts()
    b.close()
    assert got == [("timeout", "taken"), ("refusal", "bad-request")], got
    assert counts["bad-request"] == 1 and counts["timeout-taken"] == 1, counts
    assert owner.handled == []                        # dropped before handle


def _answer_at(offset_ms):
    """The owner's answer arrives ``offset_ms`` from the deadline d, while the dispatch thread is
    held; the thread decides it 2 s after d. The test's clock moves only when the test moves it."""
    b, entered, go = _busy_bench()
    owner = b.owner(mode="block")
    d = b.clock() + timedelta(seconds=10)
    fut = b.request("r", deadline=d)
    b.wait_handled(owner, 1)
    _hold(b, entered, d + timedelta(seconds=60))
    b.clock.now = d + timedelta(milliseconds=offset_ms)
    owner.release.set()                               # the answer is handed off now
    assert wait_for(lambda: b.host._jobs.qsize() == 1, LONG)     # the answer waits its turn
    b.clock.now = d + timedelta(seconds=2)
    go.set()
    out = fut.result(LONG)
    b.settle()
    counts = b.host.counts()
    b.close()
    return (out.outcome, out.reason), counts


def test_an_answer_1_ms_before_the_deadline_is_an_answer_under_a_busy_dispatch_thread():
    """Lateness by arrival, the early side: an answer that ARRIVES 1 ms before d is ``answer``
    though the busy dispatch thread decides it 2 s after d. A build that judged at decision time,
    or swept past an arrival not yet run, would end it ``timeout(taken)``. Control: 1 ms after d
    is ``timeout(taken)`` and the answer unmatched."""
    early, counts = _answer_at(-1)
    assert early == ("answer", None), early
    assert counts["answered"] == 1 and counts["unmatched-answers"] == 0, counts
    late, counts = _answer_at(1)
    assert late == ("timeout", "taken"), late
    assert counts["unmatched-answers"] == 1, counts


def test_the_sweep_waits_for_an_earlier_arrival_and_a_late_answer_stays_late():
    """The mechanism: a hand-off that arrived before d and still waits for room (simulated
    here by its arrival alone) holds the sweep, so its request is not ended before it is decided;
    an answer that arrives after d meanwhile is unmatched all the same, and the request ends
    ``timeout(taken)`` once that earlier arrival has gone."""
    b = Bench()
    owner = b.owner(mode="block")
    b.allow()
    d = b.clock() + timedelta(seconds=10)
    fut = b.request("r", deadline=d)
    b.wait_handled(owner, 1)
    waiting = object()
    with b.host._arrivals_lock:
        b.host._arrivals[waiting] = d - timedelta(seconds=1)
    b.clock.now = d + timedelta(milliseconds=1)
    owner.release.set()                               # its answer arrives 1 ms after d
    assert wait_for(lambda: b.host.counts()["unmatched-answers"] == 1, LONG), b.host.counts()
    b.settle()
    assert not fut.done(), fut.result()               # held by the arrival at d - 1 s
    with b.host._arrivals_lock:
        del b.host._arrivals[waiting]
    b.settle()
    out = fut.result(LONG)
    b.close()
    assert (out.outcome, out.reason) == ("timeout", "taken"), out


def test_what_was_due_at_an_arrival_is_ended_before_it_is_decided():
    """WHEN A DEADLINE FALLS (reqhost module text): before the dispatch thread decides a hand-off,
    it ends every request due at that hand-off's arrival. With one pending slot, a request that
    arrives after the only pending request's deadline takes the slot that request held; it is
    never ``busy`` for it. Control: one that arrives before that deadline is ``busy``."""
    b = Bench(request_queue_limit=1)
    owner = b.owner(mode="block")
    b.allow()
    first = b.request("first", deadline=b.clock() + timedelta(seconds=1))
    b.wait_handled(owner, 1)
    early = b.request("early")
    assert (early.result(LONG).outcome, early.result(LONG).reason) == ("refusal", "busy")
    b.clock.step(2.0)                                 # first's deadline has passed
    after = b.request("after")
    b.settle()
    refused = after.done() and after.result().reason == "busy"
    ended = first.result(LONG)
    owner.release.set()
    b.close()
    assert (ended.outcome, ended.reason) == ("timeout", "taken"), ended
    assert not refused, "refused busy for the slot of a request due to end at its arrival"


# ---- a request decided during or after close() never becomes pending ------------------- #
def test_a_request_decided_during_or_after_close_is_not_delivered_and_never_pending():
    """Every request the dispatch thread still decides once close()
    has begun ends at once ``not-delivered`` and creates no pending request: one inside a slow
    ``may_ask`` when close() comes, and one queued behind it, whose hook is never called."""
    host = _host()
    owner = TOwner()
    host.register_owner(owner)
    entered, go, asked = threading.Event(), threading.Event(), []

    def hook(stamp, verb, verified):
        asked.append(stamp)
        if stamp == "harness:slow":
            entered.set()
            assert go.wait(LONG)
        return True
    host.set_may_ask(3, hook)
    deadline = utc_now() + timedelta(seconds=60)
    inside = host.request("harness:slow", VERB, {}, request_id="inside", deadline=deadline)
    assert entered.wait(LONG)
    behind = host.request("harness:b", VERB, {}, request_id="behind", deadline=deadline)
    threading.Timer(0.3, go.set).start()              # the hook lets go while close() waits
    host.close()
    got = [(f.result(LONG).outcome, f.result(LONG).reason) for f in (inside, behind)]
    assert got == [("refusal", "not-delivered")] * 2, got
    assert asked == ["harness:slow"] and not host._pending and owner.handled == []


# ---- minor: dispatch_thread on a closed host ----------------------------------------------- #
def test_reading_dispatch_thread_after_close_starts_no_thread():
    """On a host that never started its dispatch thread (a PluginManager that
    ran only 0.1 plug-ins), reading ``dispatch_thread`` after close() starts no thread, and a
    second close() is quiet."""
    host = RequestHost(None, name="main")
    host.close()
    thread = host.dispatch_thread
    started = thread.ident is not None                # a closed host's loop may end at once
    if thread.is_alive():                             # leave nothing running on a red build
        host._jobs.put((None, reqhost._STOP))
        thread.join(2)
    assert not started, "reading dispatch_thread on a closed host started a dispatch thread"
    host.close()


# ---- the owner's queue holds only what the host holds pending ------------------------- #
def test_a_request_past_its_deadline_before_handle_is_dropped_and_counted():
    """REQ-REQREP-OWNER-QUEUE SERIAL OWNER: a waiting request whose deadline passes before
    its handle starts is dropped before handle and counted ``expired``; a started one finishes."""
    b = Bench()
    owner = b.owner(mode="block")
    b.allow()
    first = b.request("first")
    b.wait_handled(owner, 1)
    late = b.request("late", deadline=b.clock() + timedelta(seconds=1))
    b.settle()
    b.step(2.0)                                       # late's deadline falls while it waits
    assert late.result(LIVENESS_S).outcome == "timeout"
    owner.release.set()
    assert first.result(LONG).outcome == "answer"     # the started one finished
    assert wait_for(lambda: owner.counts()["expired"] == 1, LIVENESS_S), owner.counts()
    assert [r.request_id for r in owner.handled] == ["first"]
    b.close()


def test_no_stale_request_runs_after_close():
    """close() stops the owner's worker promptly; what waits is never handled."""
    host = _host()
    owner = TOwner(mode="block")
    host.register_owner(owner)
    for i in range(5):
        host.request("harness:a", VERB, {}, request_id=f"w{i}",
                     deadline=utc_now() + timedelta(seconds=30))
    assert wait_for(lambda: owner.handled, LIVENESS_S)
    host._call(lambda: None)
    host.close()
    owner.release.set()
    owner._worker.join(LIVENESS_S)
    assert not owner._worker.is_alive()               # the worker ended with the running one
    assert [r.request_id for r in owner.handled] == ["w0"]


# ---- the stamp note: publish_from is private, and the RISK says why --------------------------- #
def test_publish_from_is_private_and_the_risk_names_the_in_process_route():
    """RISK-REQREP-ACCEPTED-LIMITS ``limit-identity``: the in-process route is named."""
    assert not hasattr(RequestHost, "publish_from") and hasattr(RequestHost, "_publish_from")
    doc = reqhost.__doc__
    assert "limit-identity" in doc and "_publish_from" in doc and "HostLink" in doc


# ---- a control frame naming verbs/ is weighed ---------------------------------------------- #
def test_a_control_frame_naming_a_verbs_namespace_is_weighed():
    """The weight check of 0.6 skips only a BUS frame under verbs/ or replies/ (its
    bound is 256 KiB); a control frame is weighed whatever ``ns`` it names."""
    pad = "x" * 70_000
    assert SubprocessPlugin._overweight({"_ctl": "health", "ns": "verbs/decision_file/request",
                                         "pad": pad})
    assert SubprocessPlugin._overweight({"_ctl": "health", "ns": "replies/plugin/a", "pad": pad})
    assert not SubprocessPlugin._overweight({"ns": "verbs/decision_file/request",
                                             "type": "state", "val": {"pad": pad}})
