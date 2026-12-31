"""In one process: the outcome guarantee, stamps, threads. Expectations come from the specification.

These tests were written from the spec's text, apart from the code. The owner's waiting requests
are read through ``_waiting`` (its queue is a deque), the host's publish is ``_publish_from``,
and the leak test counts only the threads it starts. The test of the
bypass inventory records the accepted RISK ``limit-identity``, which the module text of
``compose_plugins.reqhost`` names."""
from __future__ import annotations

import gc
import random
import threading
import time
from collections import Counter
from datetime import timedelta

import psutil
import pytest

from composebus.bus import ComposeIOBus
from compose_plugins.reqhost import HostLink, Peer, RequestHost
from compose_plugins.requests import (Asker, Outcome, Owner, request_namespace, utc_now,
                                      utc_text)

from reqrep_helpers import LIVENESS_S, VERB, Bench, Collector, asked
from wave2_helpers import wait_for

TEXT_UNSTAMPED = ("The host did not stamp this request, so it is not answered. You cannot repair "
                  "your own identity. Stop and report it to the operator.")


def _waiting(owner) -> int:
    """The requests that wait in an owner's library queue."""
    q = owner._queue
    return q.qsize() if hasattr(q, "qsize") else len(q)


def _real_host(**kw):
    bus = ComposeIOBus(bus_id="bus-main")
    host = RequestHost(bus, name="main", **kw)
    host.set_may_ask(2, lambda s, v, verified: True)
    return bus, host


class SleepyOwner(Owner):
    verb = VERB

    def __init__(self, delay=lambda: 0.0):
        self.delay = delay
        self.count = 0
        super().__init__()

    def handle(self, request):
        self.count += 1
        time.sleep(self.delay())
        return {"rid": request.request_id}


# --------------------------------------------------------------------------- #
# 1. Exactly one ending
# --------------------------------------------------------------------------- #
def test_deadline_racing_answers_one_ending_each():
    """IF-REQREP-WIRE match, REQ-REQREP-ENDINGS: a deadline racing an answer gives ONE ending,
    on the peer's link and the host's counters, never zero and never two."""
    rnd = random.Random(7)
    bus, host = _real_host()
    owner = SleepyOwner(lambda: rnd.uniform(0, 0.004))
    host.register_owner(owner)
    link = host.carry("harness:agent-7")
    got = []
    link.listen(link.reply_to, got.append)
    collector = Collector(bus)
    n = 300
    for i in range(n):
        dl = utc_now() + timedelta(milliseconds=rnd.choice([0, 1, 2, 3, 5, 8, 13]))
        link.publish(request_namespace(VERB), {"v": 1, "request_id": f"q{i}", "deadline":
                     utc_text(dl), "verb": VERB, "payload": {}})
        time.sleep(rnd.uniform(0, 0.003))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and (host._pending or _waiting(owner)):
        time.sleep(0.05)
    time.sleep(0.3)
    host._call(lambda: None)
    per = Counter(m["request_id"] for m in got)
    c = host.counts()
    host.close()
    assert all(v == 1 for v in per.values()), [k for k, v in per.items() if v != 1]
    ended = sum(c[k] for k in ("answered", "timeout-taken", "not-delivered", "bad-request",
                               "failed-taken"))
    # every request has exactly one ending message (bad-request is a message here too: the
    # request_id passed step 0)
    assert len(per) == n, (len(per), c)
    assert ended == n, c
    # every answer the owner sent for a request that had already ended is unmatched
    assert c["answered"] + c["unmatched-answers"] == owner.count, (c, owner.count)
    # an in-process asker's endings never go on the bus
    assert not [x for x in collector.seen if x[0].startswith("replies/")]


def test_answer_after_the_wall_deadline_is_not_an_answer():
    """REQ-REQREP-DEADLINE-OUTCOMES / SCEN-REQREP-DEADLINE-KEPT-UNCHANGED: once the deadline has
    fallen with no answer the ending is timeout(taken), decided at d and no later. Here the
    owner answers AFTER the wall clock passed d (fake clock, no explicit expiry call)."""
    accepted_late = 0
    trials = 40
    for i in range(trials):
        b = Bench()
        owner = b.owner(mode="block")
        b.allow()
        fut = b.request(f"late{i}", deadline=b.clock() + timedelta(seconds=1))
        b.wait_handled(owner, 1)
        b.clock.step(2.0)                  # the deadline has fallen; the host has not looked yet
        owner.release.set()                # the owner answers now, after d
        out = fut.result(LIVENESS_S)
        if out.outcome == "answer":
            accepted_late += 1
        b.close()
    # the spec's expectation: zero answers accepted after the deadline fell
    assert accepted_late == 0, f"{accepted_late}/{trials} answers accepted after the deadline"


def test_duplicate_and_non_owner_answers():
    """SCEN-REQREP-LATE-AND-DUPLICATE-ANSWERS, SCEN-REQREP-ANSWER-BY-A-NON-OWNER."""
    b = Bench()
    owner = b.owner(mode="block")
    b.allow()
    asker = b.raw("harness:agent-7")
    asker.send("d1")
    b.wait_handled(owner, 1)
    good = {"v": 1, "request_id": "d1", "to": "harness:agent-7", "verb": VERB,
            "outcome": "answer", "payload": {"forged": True}}
    # the asker itself, a harness that owns nothing, and an in-process plug-in that owns
    # ANOTHER verb, each publish a correctly keyed answer on the asker's reply namespace
    asker.publish("replies/harness/agent-7", good)
    b.raw("harness:other").publish("replies/harness/agent-7", good)
    other = Peer("plugin:other", asks=(), answers=("other_verb",))
    HostLink(b.host, other).publish("replies/harness/agent-7", good)
    b.settle()
    assert asker.got == []
    assert b.host.counts()["verbs-publishes-refused"] == 3, b.host.counts()
    owner.release.set()
    assert wait_for(lambda: b.host.counts()["answered"] == 1, LIVENESS_S), b.host.counts()
    b.settle()
    # now a second answer of the owner for the same request
    b.host._host_peer  # the owner's peer
    HostLink(b.host, b.host._host_peer).publish("replies/harness/agent-7", {
        "v": 1, "request_id": "d1", "to": "harness:agent-7", "verb": VERB, "outcome": "answer",
        "payload": {"second": True}})
    b.settle()
    assert asker.outcomes() == [("answer", None)], asker.got
    assert "forged" not in asker.got[0]["payload"] and "second" not in asker.got[0]["payload"]
    assert b.host.counts()["unmatched-answers"] == 1
    assert not [x for x in b.collector.seen if x[0].startswith("replies/")]
    b.close()


def test_request_after_close_still_resolves():
    """API-REQREP-LIBRARY `future`: PluginManager/RequestHost.request never raises and EVERY
    outcome resolves the future. After close() a request must still get one ending, and gets it
    at once: by order, the future is resolved when request() returns (a closed host decides it on
    the caller's thread)."""
    bus, host = _real_host()
    host.register_owner(SleepyOwner())
    f1 = host.request("harness:a", VERB, {}, request_id="before",
                      deadline=utc_now() + timedelta(seconds=30))
    assert f1.result(LIVENESS_S).outcome == "answer"
    host.close()
    f2 = host.request("harness:a", VERB, {}, request_id="after",
                      deadline=utc_now() + timedelta(seconds=30))
    assert f2.done(), "a request after close() was not resolved when request() returned"
    try:
        out = f2.result(LIVENESS_S)
    except Exception as exc:              # concurrent.futures.TimeoutError
        pytest.fail(f"a request after close() is never resolved: {type(exc).__name__}")
    assert isinstance(out, Outcome)


def test_close_racing_requests_leaves_no_future_unresolved():
    """Host close with requests pending and arriving: every future ends exactly once."""
    unresolved = 0
    for _ in range(15):
        bus, host = _real_host()
        host.register_owner(SleepyOwner(lambda: 0.01))
        futures = []
        stop = threading.Event()

        def ask():
            i = 0
            while not stop.is_set() and i < 300:
                i += 1
                futures.append(host.request("harness:a", VERB, {}, request_id=f"r{id(stop)}{i}",
                                            deadline=utc_now() + timedelta(seconds=30)))
        t = threading.Thread(target=ask)
        t.start()
        time.sleep(0.05)
        host.close()
        time.sleep(0.02)
        stop.set()
        t.join()
        wait_for(lambda: all(f.done() for f in futures), LIVENESS_S)   # close() has joined the thread
        unresolved += sum(1 for f in futures if not f.done())
    assert unresolved == 0, f"{unresolved} futures never resolved around close()"


def test_owner_that_publishes_twice_reaches_asker_once():
    """SCEN-REQREP-ONE-ASK-ONE-OUTCOME through the libraries: Asker over a HostLink."""
    class Twice(Owner):
        verb = VERB

        def handle(self, request):
            self._send(request, "answer", {"n": 1})       # an extra answer, by hand
            return {"n": 2}
    bus, host = _real_host()
    host.register_owner(Twice())
    asker = Asker(host.carry("harness:agent-7"))
    out = asker.ask(VERB, {}, within_s=LIVENESS_S)
    assert wait_for(lambda: host.counts()["unmatched-answers"] == 1, LIVENESS_S), host.counts()
    host._call(lambda: None)
    assert out.outcome == "answer" and out.payload == {"n": 1}
    assert host.counts()["answered"] == 1 and host.counts()["unmatched-answers"] == 1
    assert asker.counts()["outcomes"] == 1
    host.close()


# --------------------------------------------------------------------------- #
# 2. Stamps
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("carrier, ok", [
    ("harness:agent-7", True), ("host:main", True),
    ("plugin:printer", False), ("bridge:b1", False), ("bridge:b1 for plugin:printer", False),
    ("host:other", False), ("harness:", False), ("harness:a b", False), ("HARNESS:x", False),
    ("harness:x:y", False), ("harness:" + "a" * 64, True), ("harness:" + "a" * 65, False),
    ("harness:-x", False), ("harness:agent-7\n", False), (None, False), (7, False),
    ("", False), ("harness:é", False),
])
def test_carrier_stamps(carrier, ok):
    """REQ-REQREP-STAMPING: an in-process carrier is harness:<id> or this host's own
    host:<name>; anything else cannot be stamped and is refusal(unstamped)."""
    b = Bench()
    owner = b.owner()
    b.allow()
    fut = b.host.request(carrier, VERB, {}, request_id="c1",
                         deadline=b.clock() + timedelta(seconds=300))
    out = fut.result(LIVENESS_S)
    if ok:
        assert out.outcome == "answer", out
        b.wait_handled(owner, 1)
        assert owner.handled[0].stamped_by == carrier
        assert owner.handled[0].stamp_verified is True
    else:
        assert (out.outcome, out.reason) == ("refusal", "unstamped"), out
        assert out.text == TEXT_UNSTAMPED and out.stops
        assert owner.handled == []
        assert not b.collector.requests()
    b.close()


@pytest.mark.parametrize("extra", [
    {"stamped_by": "harness:agent-7"}, {"stamped_by": None}, {"bus_id": "bus-main"},
    {"reply_to": "replies/harness/agent-7"}, {"stamped_by": ""}, {"bus_id": None},
])
def test_forged_fields_from_an_inprocess_link(extra):
    """SCEN-REQREP-STAMP-WRITTEN-BY-THE-ASKER, whatever the value (true, null or empty)."""
    b = Bench()
    owner = b.owner()
    b.allow()
    raw = b.raw("harness:agent-7")
    raw.send("f1", **extra)
    b.settle()
    assert raw.outcomes() == [("refusal", "unstamped")], raw.got
    assert owner.handled == [] and not b.collector.requests()
    assert b.host.counts()["unstamped"] == 1
    b.close()


def test_case_variant_and_reserved_fields_are_unknown_fields():
    """An unknown field (``Stamped_by``, ``origin_stamp``, ``arrived_via``) is ignored and not put
    on the bus; the host writes the stamp."""
    b = Bench()
    owner = b.owner()
    b.allow()
    raw = b.raw("harness:agent-7")
    raw.send("u1", Stamped_by="plugin:printer", origin_stamp="plugin:printer",
             arrived_via="mqtt-1", far_outcome="answer")
    b.settle()
    b.wait_handled(owner, 1)
    req = owner.handled[0]
    assert req.stamped_by == "harness:agent-7" and req.arrived_via is None
    on_bus = b.collector.requests()
    assert len(on_bus) == 1
    assert not set(on_bus[0]) & {"Stamped_by", "origin_stamp", "arrived_via", "far_outcome"}
    b.close()


def test_bypass_inventory_inprocess():
    """RISK-REQREP-ACCEPTED-LIMITS `limit-identity`: which in-process routes get round the guard.
    Recorded, not asserted as a failure: the route through the bus itself, and the route through
    the HostLink's reference to its host (publish_from trusts any Peer it is handed)."""
    b = Bench()
    owner = b.owner()
    # (a) code that holds the bus publishes a request with a forged stamp straight on the bus
    forged = dict(asked("bus1"), stamped_by="plugin:printer", bus_id="bus-main",
                  reply_to="replies/plugin/printer")
    b.bus.declare_command(request_namespace(VERB), keeps_value=False)
    b.bus.publish_state(request_namespace(VERB), forged, source="plugin:printer")
    b.settle()
    time.sleep(0.2)
    reached_owner_via_bus = any(r.request_id == "bus1" for r in owner.handled)
    seen_on_bus = any(v.get("request_id") == "bus1" for v in b.collector.requests())
    # (b) a plug-in in the host's process that holds a HostLink reaches the host object
    link = b.host.carry("harness:agent-7")
    host = link._host
    host._publish_from(Peer("plugin:printer", asks=[VERB]), request_namespace(VERB), asked("pf1"))
    b.settle()
    b.wait_handled(owner, 1)
    via_publish_from = [r.stamped_by for r in owner.handled if r.request_id == "pf1"]
    print("BYPASS bus: owner reached =", reached_owner_via_bus, "seen on bus =", seen_on_bus)
    print("BYPASS publish_from: owner read stamped_by =", via_publish_from)
    assert not reached_owner_via_bus           # the in-host core reads no request off the bus
    assert seen_on_bus                         # the accepted limit: subscribers see the forgery
    assert via_publish_from == ["plugin:printer"]   # a second in-process route (NOTE)
    b.close()


# --------------------------------------------------------------------------- #
# 3. A bound: the owner's own queue
# --------------------------------------------------------------------------- #
def test_owner_library_queue_is_bounded_by_the_pending_limits():
    """REQ-REQREP-OWNER-QUEUE `SERIAL OWNER`: requests that wait while a handler runs are 'in the
    bounded queue (... an in-process owner's handler queue), counted in the owner's pending count
    and weight, and so bounded by the pending limits'. Short deadlines and a slow handler."""
    bus, host = _real_host(request_queue_limit=4)
    owner = SleepyOwner(lambda: 0.25)
    host.register_owner(owner)
    i = 0
    worst = 0
    t_end = time.monotonic() + 3.0
    while time.monotonic() < t_end:
        i += 1
        host.request("harness:a", VERB, {}, request_id=f"b{i}",
                     deadline=utc_now() + timedelta(milliseconds=60))
        worst = max(worst, _waiting(owner))
        time.sleep(0.005)
    pending = len(host._pending)
    host.close()
    print("owner queue reached", worst, "while the host's pending count was at most 4; now",
          pending)
    assert worst <= 4, f"the owner's handler queue held {worst} requests, limit 4"


# --------------------------------------------------------------------------- #
# 5. Threads and descriptors
# --------------------------------------------------------------------------- #
def _threads(prefix):
    return [t for t in threading.enumerate() if t.name.startswith(prefix) and t.is_alive()]


def test_dispatch_thread_lazy_and_ended_by_close():
    bus = ComposeIOBus(bus_id="bus-main")
    before = len(_threads("request-dispatch-"))
    host = RequestHost(bus, name="lazy")
    assert len(_threads("request-dispatch-")) == before, "started before first use"
    host.set_may_ask(2, lambda s, v, verified: True)
    host.counts()
    assert len(_threads("request-dispatch-")) == before
    f = host.request("harness:a", VERB, {}, request_id="x", deadline=utc_now() +
                     timedelta(seconds=LIVENESS_S))
    assert f.result(LIVENESS_S).reason == "unknown-verb"
    assert len(_threads("request-dispatch-lazy")) == 1
    host.close()
    assert wait_for(lambda: _threads("request-dispatch-lazy") == [], LIVENESS_S)


def test_twenty_cycles_and_two_hundred_requests_leak_nothing():
    # only threads that this test starts count: in the whole suite, workers of earlier
    # tests (a TOwner in mode "block" waits up to 60 s) may still be alive when it begins
    before = set(threading.enumerate())
    proc = psutil.Process()
    gc.collect()
    # warm-up cycle
    bus, host = _real_host()
    host.register_owner(SleepyOwner())
    host.request("harness:a", VERB, {}, request_id="w", deadline=utc_now() +
                 timedelta(seconds=LIVENESS_S)).result(LIVENESS_S)
    host.close()
    gc.collect()
    time.sleep(0.3)
    fds0, th0 = proc.num_fds(), threading.active_count()
    for cycle in range(20):
        bus, host = _real_host()
        host.register_owner(SleepyOwner())
        asker = Asker(host.carry("harness:agent-7"))
        n = 200 if cycle == 0 else 10
        for i in range(n):
            if i % 2:
                assert asker.ask(VERB, {}, within_s=LIVENESS_S).outcome == "answer"
            else:
                assert host.request("harness:a", VERB, {}, request_id=f"c{cycle}-{i}",
                                    deadline=utc_now() + timedelta(seconds=LIVENESS_S)
                                    ).result(LIVENESS_S).outcome == "answer"
        assert len([t for t in _threads("request-dispatch-main") if t not in before]) == 1
        host.close()
    gc.collect()

    def left_over():
        return [t.name for t in threading.enumerate() if t.name.startswith((
            "request-dispatch", "owner-")) and t not in before]
    wait_for(lambda: not left_over() and proc.num_fds() <= fds0
             and threading.active_count() <= th0, LIVENESS_S)       # what the cycles left ends
    fds1, th1 = proc.num_fds(), threading.active_count()
    left = left_over()
    print("fds", fds0, "->", fds1, "threads", th0, "->", th1, "left", left)
    assert left == []
    assert fds1 <= fds0
    assert th1 <= th0


class _DummyLink:
    reply_to = "replies/harness/agent-7"

    def __init__(self):
        self.cb = None
        self.sent = []

    def listen(self, ns, cb):
        self.cb = cb

    def publish(self, ns, body):
        self.sent.append(body)
        if body.get("request_id") == "lib1":
            # a message that claims to end it, with a stamp that fails the strict check
            for stamp in ("bridge:b1", "bridge:b1 for plugin:printer", "plugin:", None, "x" * 300):
                self.cb({"v": 1, "request_id": "lib1", "to": "harness:agent-7",
                         "reply_to": self.reply_to, "bus_id": "bus-main", "stamped_by": stamp,
                         "verb": VERB, "outcome": "answer", "payload": {"forged": True}})


def test_asker_library_reads_stamped_by_strictly():
    """REQ-REQREP-STAMPING strict check: the asker's library reads a stamped_by it did not write
    against the four kinds; a bridge: stamp or a malformed one is not an ending."""
    link = _DummyLink()
    asker = Asker(link, reply_grace_s=0.1)
    out = asker.ask(VERB, {}, within_s=0.2, request_id="lib1")
    assert (out.outcome, out.reason) == ("timeout", "taken"), out
    assert asker.counts()["unstamped"] == 5, asker.counts()
