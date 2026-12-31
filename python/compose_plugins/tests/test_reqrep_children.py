"""Request and reply, layer 1 ([SPEC:REQREP-REQUEST-REPLY]): the host with REAL child plug-ins.

The scenarios that need a child: a child asker's reply namespace, the stamp of a child, the
guard on a child's lines, a child watcher (consented, hung), an owner child's messages, the pipe
of an owner (taken, in doubt, never written), the exit of an owner process, a restart. Each test
is named as its node in the spec. Children are ended by their own number (reqrep_helpers.Desk).
"""
from __future__ import annotations

import os
import signal
import threading
import time
from datetime import timedelta

import psutil
import pytest

from compose_plugins import reqhost
from compose_plugins.requests import FAILED_TEXT, Outcome, json_size, request_namespace, utc_text
from reqrep_helpers import (LIVENESS_S, LONG, VERB, Collector, Desk, TOwner, asked, bounded_by_control,
                            dispatch_round_trip, link_round_trip)
from test_reqrep_core import SPEC_TEXTS
from wave2_helpers import TestHost, wait_for

NS = request_namespace(VERB)


@pytest.fixture
def desk(tmp_path):
    made: list = []

    def make(**kw) -> Desk:
        made.append(Desk(tmp_path / f"desk-{len(made)}", **kw))
        return made[-1]
    try:
        yield make
    finally:
        for one in made:
            one.close()


def replies(d: Desk, domain: str) -> list:
    return d.collector.on(f"replies/plugin/{domain}")


def by_id(messages: list) -> dict:
    out: dict = {}
    for m in messages:
        out.setdefault(m["request_id"], []).append(m)
    return out


def say_request(d: Desk, domain: str, rid: str, verb: str = VERB, **fields) -> None:
    """The child ``domain`` publishes a request message it wrote by hand (as raw_plug does)."""
    fields.setdefault("deadline", d.pm.wall() + timedelta(seconds=300))
    d.do(domain, say=[[request_namespace(verb), asked(rid, verb, **fields)]])


def ticket(d: Desk, stamp: str, rid: str):
    pend = d.pm._pending.get((stamp, rid))
    return None if pend is None else pend.ticket


# --------------------------------------------------------------------------- #
# IF-REQREP-WIRE, REQ-REQREP-STAMPING
# --------------------------------------------------------------------------- #
def check_child_reply(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": [VERB]})
    tag = d.do("asker1", ask={"verb": VERB, "payload": {"a": 1}, "within_s": 30})
    out = d.outcome("asker1", tag)
    assert out[2:4] == ["answer", None] and out[6]["ok"] is True
    say_request(d, "asker1", "r-not", "other_verb")
    assert wait_for(lambda: len(replies(d, "asker1")) == 2, LONG)
    got = replies(d, "asker1")
    assert [m["outcome"] for m in got] == ["answer", "refusal"]
    assert all(m["reply_to"] == "replies/plugin/asker1" for m in got)
    assert wait_for(lambda: ["saw", "replies/plugin/asker1", "r-not", "refusal"]
                    in d.lines("asker1"), LONG)


def test_child_reply_published(desk):
    """TEST-REQREP-CHILD-REPLY-PUBLISHED."""
    check_child_reply(desk())


def test_scen_reply_to_a_child_asker(desk):
    """SCEN-REQREP-REPLY-TO-A-CHILD-ASKER."""
    check_child_reply(desk())


def check_child_stamp(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": [VERB]})
    d.do("asker1", ask={"verb": VERB, "payload": {}, "within_s": 30})
    (handle,) = d.lines("owner1", "handle")
    assert handle[2:5] == ["plugin:asker1", "test", "replies/plugin/asker1"]
    (on_bus,) = d.collector.requests()
    assert (on_bus["stamped_by"], on_bus["bus_id"], on_bus["reply_to"]) == (
        "plugin:asker1", "test", "replies/plugin/asker1")


def test_scen_stamp_of_a_child_request(desk):
    """SCEN-REQREP-STAMP-OF-A-CHILD-REQUEST."""
    check_child_stamp(desk())


def test_stamp_by_host(desk):
    """TEST-REQREP-STAMP-BY-HOST: a child, a peer inside the host, and the harness half."""
    d = desk()
    check_child_stamp(d)
    d.allowed.add(("harness:h-1", VERB))
    assert d.request("r-h", carrier="harness:h-1").result(LONG).outcome == "answer"
    assert d.lines("owner1", "handle")[-1][2] == "harness:h-1"
    for unregistered in ("harness:", "harness:a/b", "harness"):
        assert d.request("r-u", carrier=unregistered).result(LONG).reason == "unstamped"
    stamps = {m["stamped_by"] for m in d.collector.requests()}
    assert stamps == {"plugin:asker1", "harness:h-1"}


def check_forged_child(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": [VERB]})
    d.add("other1", {"asks": [VERB]})
    say_request(d, "asker1", "r-1", stamped_by="plugin:asker1")
    say_request(d, "asker1", "r-2", stamped_by="plugin:printer")
    say_request(d, "asker1", "r-3", bus_id="test")
    say_request(d, "asker1", "r-4", reply_to="replies/plugin/other1")
    assert wait_for(lambda: len(replies(d, "asker1")) == 4, LONG)
    got = replies(d, "asker1")
    assert {(m["outcome"], m["reason"], m["text"]) for m in got} == {
        ("refusal", "unstamped", SPEC_TEXTS["refusal", "unstamped"])}
    assert not d.collector.requests() and not replies(d, "other1")
    assert not d.lines("owner1", "handle") and d.pm.counts()["unstamped"] == 4


def test_forged_stamp_refused(desk):
    """TEST-REQREP-FORGED-STAMP-REFUSED."""
    check_forged_child(desk())


def test_scen_stamp_written_by_the_asker_child(desk):
    """SCEN-REQREP-STAMP-WRITTEN-BY-THE-ASKER (a child)."""
    check_forged_child(desk())


# --------------------------------------------------------------------------- #
# REQ-REQREP-PUBLISH-GUARD
# --------------------------------------------------------------------------- #
def check_unconsented_child(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": ["other_verb"]})
    exact = []
    d.bus.subscribe(NS, lambda *a: exact.append(a))
    say_request(d, "asker1", "r-1")
    assert wait_for(lambda: replies(d, "asker1"), LONG)
    d.settle()
    (got,) = replies(d, "asker1")
    assert (got["reason"], got["text"]) == ("not-allowed", SPEC_TEXTS["refusal", "not-allowed"])
    assert not d.collector.requests() and not exact
    assert not [n for n, _ in d.collector.heard if n == NS]
    assert d.pm.counts()["verbs-publishes-refused"] == 1
    assert d.pm.running("asker1").counts()["publishes_refused"] == 1
    assert not d.lines("owner1", "handle")


def test_unconsented_publish_never_on_the_bus(desk):
    """TEST-REQREP-UNCONSENTED-PUBLISH-ON-THE-BUS (the child; the peer inside the host is in
    test_reqrep_core)."""
    check_unconsented_child(desk())


def test_scen_publish_without_consent(desk):
    """SCEN-REQREP-PUBLISH-WITHOUT-CONSENT."""
    check_unconsented_child(desk())


def check_only_owner(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="block")
    d.add("owner2", {"answers": ["other_verb"]}, mode="answer", verb="other_verb")
    d.add("asker1", {"asks": [VERB]})
    say_request(d, "asker1", "r-1")
    assert wait_for(lambda: d.lines("owner1", "handle"), LONG)
    forged = {"v": 1, "request_id": "r-1", "to": "plugin:asker1", "verb": VERB,
              "outcome": "answer", "payload": {"forged": True}}
    reply_ns = "replies/plugin/asker1"
    d.do("asker1", say=[[reply_ns, forged]])
    d.do("owner2", say=[[reply_ns, forged]])
    d.pm.carry("harness:collector").publish(reply_ns, forged)
    d.settle()
    assert d.pm.counts()["verbs-publishes-refused"] == 3
    assert not replies(d, "asker1")
    (d.root / "owner1.out.go").write_text("")
    assert wait_for(lambda: replies(d, "asker1"), LONG)
    d.settle()
    (answer,) = replies(d, "asker1")
    assert answer["payload"] == {"ok": True, "rid": "r-1"}
    assert answer["stamped_by"] == "plugin:owner1"
    assert not d.collector.has("payload", {"forged": True})


def test_only_the_owner_answers(desk):
    """TEST-REQREP-ONLY-THE-OWNER-ANSWERS."""
    check_only_owner(desk())


def test_scen_answer_by_a_non_owner(desk):
    """SCEN-REQREP-ANSWER-BY-A-NON-OWNER."""
    check_only_owner(desk())


def check_no_verbs_key(d: Desk) -> None:
    d.add("owner1", {"answers": ["x"]}, mode="answer", verb="x")
    for domain, contract in (("plain7", "0.7"), ("plain6", "0.6")):
        d.add(domain, None, contract=contract)
        d.do(domain, say=[["verbs/x/request", asked("r-1", "x", now=d.pm.wall())],
                          ["verbs/x/other", {}],
                          ["replies/plugin/owner1", {"to": "x"}]])
        assert wait_for(lambda: d.pm.running(domain).counts()["publishes_refused"] == 3, LONG)
    d.add("askx", {"asks": ["x"]})
    d.do("askx", say=[["verbs/x/other", {}]])
    assert wait_for(lambda: d.pm.running("askx").counts()["publishes_refused"] == 1, LONG)
    d.settle()
    assert not d.collector.seen and not d.lines("owner1", "handle")
    assert d.lines("plain7", "start") == [["start", None]]


def test_no_verbs_key_publishes_nothing_under_verbs(desk):
    """TEST-REQREP-NO-VERBS-KEY-PUBLISHES-NOTHING-UNDER-VERBS."""
    check_no_verbs_key(desk())


def test_scen_plug_in_without_a_verbs_key(desk):
    """SCEN-REQREP-PLUG-IN-WITHOUT-A-VERBS-KEY."""
    check_no_verbs_key(desk())


def test_host_stamps_every_path(desk):
    """TEST-REQREP-HOST-STAMPS-EVERY-PATH: a child, a plug-in inside the host and a harness."""
    d = desk(level="inprocess", host_verbs=[VERB])
    owner = TOwner()
    d.pm.register_owner(owner)
    d.add("childask", {"asks": [VERB]}, floor="subprocess")
    d.add("inask", {"asks": [VERB]})
    assert d.pm.running("inask").level == "inprocess"
    assert d.pm.running("childask").level == "subprocess"
    d.allowed.add(("harness:h-1", VERB))
    for domain in ("childask", "inask"):
        tag = d.do(domain, ask={"verb": VERB, "payload": {}, "within_s": 30})
        assert d.outcome(domain, tag)[2] == "answer"
    assert d.request("r-h", carrier="harness:h-1").result(LONG).outcome == "answer"
    stamps = {m["stamped_by"] for m in d.collector.requests()}
    assert stamps == {"plugin:childask", "plugin:inask", "harness:h-1"}
    assert {r.stamped_by for r in owner.handled} == stamps
    assert all(m["bus_id"] == "test" for m in d.collector.requests())


# --------------------------------------------------------------------------- #
# REQ-REQREP-VISIBILITY
# --------------------------------------------------------------------------- #
def test_consented_child_watcher_sees_cannot_answer(desk):
    """TEST-REQREP-CONSENTED-CHILD-WATCHER-SEES-ANSWER."""
    d = desk(host_verbs=[VERB])
    owner = TOwner(mode="block")
    d.pm.register_owner(owner)
    d.add("watcher", {"watches": [VERB]})
    d.add("bystander", {"asks": ["other_verb"]})
    d.allowed.add(("harness:t", VERB))
    future = d.request("r-1")
    assert wait_for(lambda: d.lines("watcher", "saw"), LONG)
    assert d.lines("watcher", "saw") == [["saw", NS, "r-1", None]]
    d.do("watcher", say=[["replies/harness/t", {"v": 1, "request_id": "r-1", "to": "harness:t",
                                                "verb": VERB, "outcome": "answer",
                                                "payload": {"forged": True}}]])
    d.settle()
    assert d.pm.counts()["verbs-publishes-refused"] == 1 and not future.done()
    owner.release.set()
    assert future.result(LONG).payload == {"ok": True, "rid": "r-1"}
    time.sleep(0.3)
    assert d.lines("watcher", "saw") == [["saw", NS, "r-1", None]]
    assert not d.lines("bystander", "saw")
    assert not d.collector.has("payload", {"forged": True})


def _load(d: Desk, count: int, batch: int = 100) -> list:
    """``count`` requests to a live owner, ``batch`` at a time (under its queue limit)."""
    d.allowed.add(("harness:t", VERB))
    out = []
    for first in range(0, count, batch):
        futures = [d.request(f"r-{i:05d}") for i in range(first, min(first + batch, count))]
        out += [(o.outcome, o.reason) for o in (f.result(LONG) for f in futures)]
    return out


def check_hung_watcher(make) -> None:
    quiet = make(host_verbs=[VERB], queue_limit=10, write_timeout_s=5)
    quiet.pm.register_owner(TOwner())
    alone = _load(quiet, 2000)
    d = make(host_verbs=[VERB], queue_limit=10, write_timeout_s=5)
    d.pm.register_owner(TOwner())
    d.add("watcher", {"watches": [VERB]})
    d.hang("watcher")
    rss = psutil.Process().memory_info().rss
    writer = d.pm.running("watcher")._writer
    most = [0]
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            most[0] = max(most[0], writer._count())
            time.sleep(0.001)
    threading.Thread(target=watch, daemon=True).start()
    start = time.monotonic()
    outcomes = _load(d, 2000)
    stop.set()
    assert outcomes == alone == [("answer", None)] * 2000
    assert time.monotonic() - start < 120
    assert most[0] <= 10 and writer._bytes <= writer.byte_limit
    assert d.pm.running("watcher").counts()["events_dropped"] > 0
    assert psutil.Process().memory_info().rss - rss < 192 * 1024 * 1024
    for key in ("answered", "busy", "not-delivered", "timeout-taken"):
        assert d.pm.counts()[key] == quiet.pm.counts()[key]
    assert wait_for(lambda: d.pm.status("watcher").startswith("failed"), LIVENESS_S), \
        d.pm.status("watcher")


def test_hung_watcher_cannot_grow_the_host(desk):
    """TEST-REQREP-HUNG-WATCHER-GROW-THE-HOST."""
    check_hung_watcher(desk)


def test_scen_hung_watcher_under_load(desk):
    """SCEN-REQREP-HUNG-WATCHER-UNDER-LOAD."""
    check_hung_watcher(desk)


# --------------------------------------------------------------------------- #
# REQ-REQREP-FIELD-BOUNDS: the owner's message (from an owner child)
# --------------------------------------------------------------------------- #
def _owner_message(rid: str, size: "int | None" = None, **more) -> dict:
    msg = {"v": 1, "request_id": rid, "to": "plugin:asker1", "verb": VERB, "outcome": "answer",
           "payload": {"r": rid}}
    msg.update(more)
    if size is not None:
        msg["pad"] = ""
        msg["pad"] = "x" * (size - json_size(msg))
        assert json_size(msg) == size
    return msg


def check_owner_message_bounds(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="silent")
    d.add("asker1", {"asks": [VERB]})
    d.add("asker2", {"asks": [VERB]})
    rids = ["r-a", "r-b", "r-c", "r-d", "r-e", "r-f", "r-g"]
    for rid in rids:
        say_request(d, "asker1", rid)
    assert wait_for(lambda: d.pm.owner_load(VERB)[0] == 7, LONG)
    control = link_round_trip(d, "owner1")      # the link's do round trip: no owner message in it
    sent = [_owner_message("r-a", 256 * 1024), _owner_message("r-b", 256 * 1024 + 1),
            _owner_message("r-c", payload={"b": "x" * (65536 - 8)}),
            _owner_message("r-d", payload={"b": "x" * (65537 - 8)}),
            _owner_message("r-f", outcome="relay"),
            _owner_message("r-g", stamped_by="plugin:printer", verb="other", v=2,
                           text="mine", reached=True)]
    start = time.monotonic()
    d.do("owner1", say=[["replies/plugin/asker1", m] for m in sent]
         + [["replies/plugin/asker2", _owner_message("r-e")]])
    assert wait_for(lambda: len(replies(d, "asker1")) == 5, LONG)
    bounded_by_control(time.monotonic() - start, control, 2.0, "the endings of the owner's messages")
    d.settle()
    got = {k: v[0] for k, v in by_id(replies(d, "asker1")).items()}
    assert set(got) == {"r-a", "r-c", "r-d", "r-f", "r-g"}
    assert got["r-a"]["outcome"] == got["r-c"]["outcome"] == "answer"
    for rid in ("r-d", "r-f"):
        assert (got[rid]["outcome"], got[rid]["reason"], got[rid]["reached"]) == (
            "failed", "owner-error", True)
    g = got["r-g"]
    assert (g["stamped_by"], g["verb"], g["v"], "text" in g, "reached" in g) == (
        "plugin:owner1", VERB, 1, False, False)
    counts = d.pm.counts()
    assert (counts["unmatched-answers"], counts["answers-refused"], counts["failed-taken"]) == (
        2, 2, 2)
    assert d.pm.owner_load(VERB)[0] == 2 and not replies(d, "asker2")
    assert not [v for _, v in d.collector.seen if isinstance(v, dict) and "pad" in v]


def test_owner_message_bounds(desk):
    """TEST-REQREP-OWNER-MESSAGE-BOUNDS."""
    check_owner_message_bounds(desk())


def test_scen_oversize_owner_answer(desk):
    """SCEN-REQREP-OVERSIZE-OWNER-ANSWER (r-d of the bounds above)."""
    check_owner_message_bounds(desk())


def test_owner_failure_is_failed_taken_child(desk):
    """TEST-REQREP-OWNER-FAILURE-FAILED-TAKEN: a child owner's handle raises, and its library
    answers 65,537 bytes, which it sends as error."""
    d = desk()
    d.pm.wall = d.clock             # frozen: no request can end by a deadline, so each ends by its failure
    d.add("raiser", {"answers": ["raises"]}, mode="raise", verb="raises")
    d.add("bigger", {"answers": ["too_big"]}, mode="big", verb="too_big")
    d.allowed.update({("harness:t", "raises"), ("harness:t", "too_big")})
    control = link_round_trip(d, "raiser")      # the link's do round trip: no request in it
    for verb in ("raises", "too_big"):
        start = time.monotonic()
        out = d.request("r-1", verb).result(LONG)
        bounded_by_control(time.monotonic() - start, control, 2.0, f"the ending of {verb}")
        assert (out.outcome, out.reason, out.reached, out.stops, out.text) == (
            "failed", "owner-error", True, False, FAILED_TEXT)
    assert d.pm.counts()["failed-taken"] == 2 and "handler-raised" not in d.pm.counts()
    assert not [v for _, v in d.collector.seen if isinstance(v, dict) and v.get("outcome") == "error"]


# --------------------------------------------------------------------------- #
# REQ-REQREP-ENDINGS: the ten endings through children
# --------------------------------------------------------------------------- #
def ten_endings(d: Desk) -> dict:
    """One request of a child asker for each of the ten outcomes; what its reply namespace got,
    by request_id. ``request_queue_limit`` of the desk is 2."""
    d.pm.wall = d.clock
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("held", {"answers": ["held"]}, mode="answer", verb="held")
    d.add("raiser", {"answers": ["raises"]}, mode="raise", verb="raises")
    d.add("downer", {"answers": ["downverb"]}, enable=False)
    d.add("asker1", {"asks": [VERB, "held", "raises", "downverb", "nobody"]})
    d.hang("held")
    soon = d.clock() + timedelta(seconds=5)
    say_request(d, "asker1", "r-answer")
    say_request(d, "asker1", "r-taken", "held", deadline=soon, payload={"b": "x" * 60000})
    assert wait_for(lambda: getattr(ticket(d, "plugin:asker1", "r-taken"), "state", "") ==
                    "writing", LONG)
    say_request(d, "asker1", "r-not-delivered", "held", deadline=soon)
    say_request(d, "asker1", "r-busy", "held")
    say_request(d, "asker1", "r-failed", "raises")
    say_request(d, "asker1", "r-down", "downverb")
    say_request(d, "asker1", "r-unknown", "nobody")
    say_request(d, "asker1", "r-not-allowed", "secret")
    say_request(d, "asker1", "r-unstamped", stamped_by="plugin:asker1")
    say_request(d, "asker1", "r-bad", deadline=d.clock() - timedelta(seconds=1))
    assert wait_for(lambda: len(replies(d, "asker1")) == 8, LONG), replies(d, "asker1")
    d.clock.step(5)
    d.pm._call(d.pm._expire_due)
    assert wait_for(lambda: len(replies(d, "asker1")) == 10, LONG)
    d.settle()
    return by_id(replies(d, "asker1"))


EXPECTED = {"r-answer": ("answer", None), "r-taken": ("timeout", "taken"),
            "r-not-delivered": ("refusal", "not-delivered"), "r-busy": ("refusal", "busy"),
            "r-failed": ("failed", "owner-error"), "r-down": ("refusal", "down"),
            "r-unknown": ("refusal", "unknown-verb"), "r-not-allowed": ("refusal", "not-allowed"),
            "r-unstamped": ("refusal", "unstamped"), "r-bad": ("refusal", "bad-request")}
COUNTER = {"r-answer": "answered", "r-taken": "timeout-taken", "r-not-delivered": "not-delivered",
           "r-busy": "busy", "r-failed": "failed-taken", "r-down": "down",
           "r-unknown": "unknown-verb", "r-not-allowed": "not-allowed",
           "r-unstamped": "unstamped", "r-bad": "bad-request"}


def check_every_ending(d: Desk) -> None:
    got = ten_endings(d)
    assert {rid: len(ms) for rid, ms in got.items()} == dict.fromkeys(EXPECTED, 1)
    for rid, (kind, reason) in EXPECTED.items():
        m = got[rid][0]
        assert (m["outcome"], m.get("reason")) == (kind, reason), rid
        if kind != "answer":
            assert m["text"] == SPEC_TEXTS[kind, reason]
    counts = d.pm.counts()
    for counter in COUNTER.values():
        assert counts[counter] == 1, (counter, counts)


def test_every_ending(desk):
    """TEST-REQREP-EVERY-ENDING."""
    check_every_ending(desk(request_queue_limit=2))


def test_scen_one_message_per_outcome(desk):
    """SCEN-REQREP-ONE-MESSAGE-PER-OUTCOME."""
    check_every_ending(desk(request_queue_limit=2))


def test_counters_are_the_hosts(desk):
    """TEST-REQREP-COUNTERS-THE-HOSTS."""
    d = desk(request_queue_limit=2)
    ten_endings(d)
    counts = d.pm.counts()
    assert tuple(counts) == reqhost.HOST_COUNTERS
    assert "handler-raised" not in counts
    for counter in COUNTER.values():
        assert counts[counter] == 1
    assert counts["verbs-publishes-refused"] == 1          # the not-allowed one
    assert counts["claimed-requests"] == 0                  # no process sends one in this build


def test_one_dispatch_thread(desk, monkeypatch):
    """TEST-REQREP-ONE-DISPATCH-THREAD."""
    where: list = []
    tell = reqhost.RequestHost._tell

    def watched(self, *args):
        where.append(threading.current_thread())
        return tell(self, *args)
    monkeypatch.setattr(reqhost.RequestHost, "_tell", watched)
    d = desk(request_queue_limit=2)
    ten_endings(d)
    d.allowed.update({("harness:t", v) for v in (VERB, "held", "raises", "downverb", "nobody")})
    held = [d.request(f"i-held-{n}", "held") for n in range(2)]      # its queue (of 2) is full
    d.settle()
    control = dispatch_round_trip(d.pm)      # no request and no refusal in it
    timed = {}
    for rid, verb in (("i-down", "downverb"), ("i-busy", "held"), ("i-answer", VERB),
                      ("i-failed", "raises"), ("i-unknown", "nobody"), ("i-no", "secret")):
        start = time.monotonic()
        out = d.request(rid, verb).result(LONG)     # the clock is frozen (ten_endings): ended by cause
        timed[rid] = (out.outcome, out.reason, time.monotonic() - start)
    assert timed["i-down"][:2] == ("refusal", "down") and timed["i-busy"][:2] == ("refusal", "busy")
    bounded_by_control(timed["i-down"][2], control, 1.0, "refusal(down)")
    bounded_by_control(timed["i-busy"][2], control, 1.0, "refusal(busy)")
    os.kill(d.pid("held"), signal.SIGKILL)
    assert [f.result(LONG).reason for f in held] == ["not-delivered"] * 2
    d.settle()
    dispatch = d.pm.dispatch_thread
    assert where and all(t is dispatch for t in where)
    assert [t for t in threading.enumerate() if t.name.startswith("request-dispatch-")
            and t.name.endswith("testhost")] == [dispatch]


def check_down_at_once(d: Desk) -> None:
    """refusal(down) at once: the host's clock is frozen, so no ending comes from a deadline, and
    each is bounded by the control, a round trip of the host's dispatch thread with nothing queued
    (no request and no refusal in it), and the 1 s this test promises."""
    d.pm.wall = d.clock
    d.add("owner1", {"answers": [VERB]}, mode="answer", enable=False)
    d.allowed.add(("harness:t", VERB))
    took = {}

    def ask(rid):
        start = time.monotonic()
        out = d.request(rid).result(LONG)
        assert (out.outcome, out.reason) == ("refusal", "down"), (rid, out)
        took[rid] = time.monotonic() - start
    ask("installed")
    assert d.pm.enable("owner1", operator="op") == "running"
    control = dispatch_round_trip(d.pm)
    d.pm.disable("owner1", operator="op")
    ask("stopped")
    d.pm.enable("owner1", operator="op")
    assert wait_for(lambda: d.pm.status("owner1") == "running", LONG)
    os.kill(d.pid("owner1"), signal.SIGKILL)
    assert wait_for(lambda: d.pm.status("owner1").startswith("failed"), LONG)
    ask("failed")
    d.pm._set_status("owner1", "degraded(a test)")          # not running is down
    ask("degraded")
    assert not d.lines("owner1", "handle")
    for rid, t in took.items():
        bounded_by_control(t, control, 1.0, f"refusal(down) of the {rid} owner")


def test_down_is_at_once(desk):
    """TEST-REQREP-DOWN-AT-ONCE (the statuses of this code: Q-REQREP-STOPPING)."""
    check_down_at_once(desk())


def test_scen_down_owner(desk):
    """SCEN-REQREP-DOWN-OWNER."""
    check_down_at_once(desk())


# --------------------------------------------------------------------------- #
# The exit of an owner process
# --------------------------------------------------------------------------- #
def stuck_owner(d: Desk, domain: str = "owner1", mode: str = "answer") -> float:
    """A frozen host clock and an owner child that hangs; the result is the control of the
    child's link, its do round trip before the hang (:func:`link_round_trip`): no ending and no read of
    the owner's exit is in it."""
    d.pm.wall = d.clock
    d.add(domain, {"answers": [VERB]}, mode=mode)
    d.allowed.add(("harness:t", VERB))
    control = link_round_trip(d, domain)
    d.hang(domain)
    return control


def check_owner_exit(d: Desk) -> dict:
    """The owner's process exits with requests written, written in part and queued: each ends at
    once (bounded by the link's control; the frozen clock rules out a deadline)."""
    control = stuck_owner(d)
    futures = {rid: d.request(rid, payload=payload) for rid, payload in (
        ("r-1", {}), ("r-2", {}), ("r-part", {"b": "x" * 65000}), ("r-4", {}))}
    assert wait_for(lambda: [getattr(ticket(d, "harness:t", r), "state", "")
                             for r in ("r-1", "r-2", "r-part", "r-4")] ==
                    ["written", "written", "writing", "queued"], LONG)
    start = time.monotonic()
    os.kill(d.pid("owner1"), signal.SIGKILL)
    outs = {rid: f.result(LONG) for rid, f in futures.items()}
    bounded_by_control(time.monotonic() - start, control, 1.5, "the endings at the owner's exit")
    return outs


def test_owner_exit_ends_taken_as_failed(desk):
    """TEST-REQREP-OWNER-EXIT-ENDS-TAKEN-AS-FAILED."""
    d = desk()
    outs = check_owner_exit(d)
    for rid in ("r-1", "r-2"):
        o = outs[rid]
        assert (o.outcome, o.reason, o.reached, o.stops, o.text) == (
            "failed", "owner-stopped", True, False, FAILED_TEXT)
    assert d.pm.counts()["failed-taken"] == 3


def test_owner_exit_ends_part_written_as_failed(desk):
    """TEST-REQREP-OWNER-EXIT-ENDS-PART-WRITTEN-AS-FAILED."""
    d = desk()
    o = check_owner_exit(d)["r-part"]
    assert (o.outcome, o.reason, o.reached, o.text) == ("failed", "owner-stopped", True,
                                                        FAILED_TEXT)


def test_owner_exit_ends_unwritten_as_not_delivered(desk):
    """TEST-REQREP-OWNER-EXIT-ENDS-UNWRITTEN-AS-DELIVERED."""
    d = desk()
    o = check_owner_exit(d)["r-4"]
    assert (o.outcome, o.reason, o.text) == ("refusal", "not-delivered",
                                             SPEC_TEXTS["refusal", "not-delivered"])
    assert d.pm.counts()["not-delivered"] == 1
    assert d.pm.resume("owner1") == "running"
    time.sleep(0.5)
    assert "r-4" not in [x[1] for x in d.lines("owner1", "handle")]


def test_scen_owner_process_exits(desk):
    """SCEN-REQREP-OWNER-PROCESS-EXITS."""
    d = desk()
    outs = check_owner_exit(d)
    assert [(o.outcome, o.reason) for o in outs.values()] == [
        ("failed", "owner-stopped")] * 3 + [("refusal", "not-delivered")]


# --------------------------------------------------------------------------- #
# REQ-REQREP-TAKEN, REQ-REQREP-DEADLINE-OUTCOMES (a child owner's pipe)
# --------------------------------------------------------------------------- #
def check_pipe_at_deadline(d: Desk) -> dict:
    """r-whole fits whole in the hung owner's pipe, r-part is written in part, r-none waits
    behind it; then the deadline falls, and then the owner reads again."""
    stuck_owner(d)
    when = d.clock() + timedelta(seconds=60)
    futures = {rid: d.request(rid, payload=payload, deadline=when) for rid, payload in (
        ("r-whole", {}), ("r-part", {"b": "x" * 65000}), ("r-none", {}))}
    assert wait_for(lambda: [getattr(ticket(d, "harness:t", r), "state", "") for r in futures]
                    == ["written", "writing", "queued"], LONG)
    d.clock.step(60)
    d.pm._call(d.pm._expire_due)
    outs = {rid: (f.result(LONG).outcome, f.result(LONG).reason) for rid, f in futures.items()}
    os.kill(d.pid("owner1"), signal.SIGCONT)
    assert wait_for(lambda: len(d.lines("owner1", "handle")) == 2, LONG)
    time.sleep(0.5)
    outs["handled"] = [x[1] for x in d.lines("owner1", "handle")]
    return outs


def test_taken_is_the_whole_line(desk):
    """TEST-REQREP-TAKEN-THE-WHOLE-LINE."""
    outs = check_pipe_at_deadline(desk())
    assert outs["r-whole"] == ("timeout", "taken") and outs["r-none"] == ("refusal",
                                                                          "not-delivered")


def test_partial_write_is_in_doubt(desk):
    """TEST-REQREP-PARTIAL-WRITE-IN-DOUBT."""
    outs = check_pipe_at_deadline(desk())
    assert outs["r-part"] == ("timeout", "taken") and "r-part" in outs["handled"]


def test_unwritten_is_never_written_later(desk):
    """TEST-REQREP-UNWRITTEN-WRITTEN-LATER."""
    outs = check_pipe_at_deadline(desk())
    assert "r-none" not in outs["handled"]


def test_not_delivered_vs_taken(desk):
    """TEST-REQREP-DELIVERED-VS-TAKEN."""
    outs = check_pipe_at_deadline(desk())
    assert (outs["r-none"], outs["r-whole"]) == (("refusal", "not-delivered"),
                                                 ("timeout", "taken"))


def test_queued_at_deadline_is_not_delivered(desk):
    """TEST-REQREP-QUEUED-AT-DEADLINE-DELIVERED."""
    outs = check_pipe_at_deadline(desk())
    assert outs["r-none"] == ("refusal", "not-delivered") and "r-none" not in outs["handled"]


def test_scen_whole_line_written(desk):
    """SCEN-REQREP-WHOLE-LINE-WRITTEN."""
    outs = check_pipe_at_deadline(desk())
    assert (outs["r-whole"], outs["r-none"]) == (("timeout", "taken"),
                                                 ("refusal", "not-delivered"))


def test_scen_partly_written_at_deadline(desk):
    """SCEN-REQREP-PARTLY-WRITTEN-AT-DEADLINE."""
    assert check_pipe_at_deadline(desk())["r-part"] == ("timeout", "taken")


def test_scen_not_taken_and_taken_at_deadline(desk):
    """SCEN-REQREP-NOT-TAKEN-AND-TAKEN-AT-DEADLINE."""
    outs = check_pipe_at_deadline(desk())
    assert outs["r-none"] == ("refusal", "not-delivered")
    assert outs["r-whole"] == ("timeout", "taken")


# --------------------------------------------------------------------------- #
# REQ-REQREP-COMMAND-NAMESPACES
# --------------------------------------------------------------------------- #
def check_restart(tmp_path) -> None:
    d = Desk(tmp_path / "first")
    try:
        d.add("owner1", {"answers": [VERB]}, mode="block")
        d.allowed.add(("harness:t", VERB))
        futures = [d.request(f"r-{i}") for i in range(3)]
        assert wait_for(lambda: d.lines("owner1", "handle"), LONG)
    finally:
        d.close()
    # the owner process ended before the host did: each taken request is failed(taken)
    assert [(f.result(LONG).outcome, f.result(LONG).reached) for f in futures] == [
        ("failed", True)] * 3
    host = TestHost(tmp_path / "first" / "state", "subprocess")
    again = Desk(tmp_path / "first", host=host)
    try:
        handled = len(again.lines("owner1", "handle"))
        (again.root / "owner1.out.go").write_text("")
        assert again.pm.resume("owner1") == "running"
        time.sleep(1.0)
        assert len(again.lines("owner1", "handle")) == handled == 1
        assert not again.collector.seen
    finally:
        again.close()


def test_restart_replays_no_request(tmp_path):
    """TEST-REQREP-RESTART-REPLAYS-NO-REQUEST."""
    check_restart(tmp_path)


def test_scen_restart_with_pending_requests(tmp_path):
    """SCEN-REQREP-RESTART-WITH-PENDING-REQUESTS."""
    check_restart(tmp_path)


def check_never_retained(d: Desk) -> None:
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": [VERB]})
    d.do("asker1", ask={"verb": VERB, "payload": {}, "within_s": 30})
    assert d.collector.requests() and replies(d, "asker1")
    late = Collector(d.bus)
    time.sleep(0.2)
    assert not late.seen
    for name in (NS, "replies/plugin/asker1"):
        ns = d.bus.get_namespace(name)
        assert d.bus.get_state(name) is None
        assert (ns.command, ns.keeps_value) == (True, False)


def test_request_and_reply_are_never_retained(desk):
    """TEST-REQREP-REQUEST-AND-REPLY-RETAINED."""
    check_never_retained(desk())


def test_scen_subscriber_after_the_answer(desk):
    """SCEN-REQREP-SUBSCRIBER-AFTER-THE-ANSWER."""
    check_never_retained(desk())


def check_a_later_subscriber_is_given_none(d: Desk) -> None:
    """Two asks end, so the request name and the asker's reply name each carry two values on the
    host's bus. Then an exact and a pattern subscriber come on each name. Neither is given anything
    when it subscribes; on ANY name that alone holds, since subscribe hands nothing at the join.
    What fails on a name that keeps its value is the next publish, of the last value again: each
    later subscriber must be called once, with None as old, so it is given none of the earlier
    values, neither as old nor by an equal value going unreported (the form of composebus's
    test_a_subscriber_that_comes_later_is_given_none_of_them)."""
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": [VERB]})
    reply_to = "replies/plugin/asker1"
    for _ in range(2):
        d.do("asker1", ask={"verb": VERB, "payload": {}, "within_s": 30})
    assert len(d.collector.on(NS)) == len(replies(d, "asker1")) == 2
    late: dict = {}
    for name in (NS, reply_to):
        exact, pattern = late[name] = ([], [])
        d.bus.subscribe(name, lambda n, new, old, got=exact: got.append((new, old)))
        d.bus.subscribe_pattern(name.split("/")[0] + "/*",
                                lambda n, new, old, got=pattern, want=name:
                                got.append((new, old)) if n == want else None)
    assert all(exact == pattern == [] for exact, pattern in late.values()), \
        "given something when it subscribed"
    for name, (exact, pattern) in late.items():
        last = d.collector.on(name)[-1]
        d.bus.publish_state(name, last)
        assert exact == [(last, None)], f"later exact subscriber of {name} was given {exact}"
        assert pattern == [(last, None)], f"later pattern subscriber of {name} was given {pattern}"


def test_a_subscriber_that_comes_later_is_given_none_of_them(desk):
    """REQ-REQREP-COMMAND-NAMESPACES ("never given to a subscriber that comes later"), for the
    request name and a reply name on the host's bus; its control, a name that keeps its value, is
    in test_reqrep_negative_controls."""
    d = desk()
    check_a_later_subscriber_is_given_none(d)
    assert d.bus.get_state(NS) is None and d.bus.get_state("replies/plugin/asker1") is None


# --------------------------------------------------------------------------- #
# REQ-REQREP-OWNER-QUEUE (a child owner)
# --------------------------------------------------------------------------- #
def test_pending_counts_taken_too(desk):
    """TEST-REQREP-PENDING-COUNTS-TAKEN-TOO."""
    d = desk()
    d.add("owner1", {"answers": [VERB]}, mode="silent")
    d.allowed.add(("harness:t", VERB))
    futures = [d.request(f"r-{i:04d}") for i in range(10)]
    assert wait_for(lambda: all(getattr(ticket(d, "harness:t", f"r-{i:04d}"), "state", "")
                                == "written" for i in range(10)), LONG)
    d.hang("owner1")
    futures += [d.request(f"r-{i:04d}") for i in range(10, 256)]
    d.settle()
    count, weight = d.pm.owner_load(VERB)
    assert count == 256 and not any(f.done() for f in futures)
    lines = sum(d.pm._pending[("harness:t", f"r-{i:04d}")].weight for i in range(256))
    assert weight == lines
    assert d.request("r-0256").result(LONG).reason == "busy"


def test_request_lines_are_never_replaced(desk):
    """TEST-REQREP-REQUEST-LINES-REPLACED."""
    d = desk(queue_limit=100)
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.allowed.add(("harness:t", VERB))
    d.hang("owner1")
    for n in range(1000):                         # the states first: the queue ends full of events
        d.bus.publish_state("plugins/owner1/s", {"n": n})
    for n in range(1000):
        d.bus.publish_event("plugins/owner1/job", "job", {"n": n})
    run = d.pm.running("owner1")
    before = run.counts()
    futures = [d.request(f"r-{i}") for i in range(20)]
    d.settle()
    assert run.counts()["events_dropped"] == before["events_dropped"] > 0
    assert run.counts()["states_replaced"] == before["states_replaced"]
    assert d.pm.owner_load(VERB)[0] == 20
    # each request line waits as a COMMAND (never dropped or replaced) or is in the pipe already
    tickets = [ticket(d, "harness:t", f"r-{i}") for i in range(20)]
    waiting = sum(1 for entry in run._writer._waits if len(entry) > 2 and not entry[3])
    assert waiting + sum(t.state in ("writing", "written") for t in tickets) == 20
    assert not [t for t in tickets if t.state == "unwritten"]
    os.kill(d.pid("owner1"), signal.SIGCONT)
    assert [f.result(LONG).outcome for f in futures] == ["answer"] * 20


# --------------------------------------------------------------------------- #
# REQ-REQREP-BRIDGES principle 3, REQ-REQREP-OWNER-DEDUPE (children)
# --------------------------------------------------------------------------- #
def check_deadline_kept(d: Desk) -> None:
    d.pm.wall = d.clock
    d.add("owner1", {"answers": [VERB]}, mode="silent")
    d.allowed.add(("harness:t", VERB))
    when = d.clock() + timedelta(seconds=9, milliseconds=876)
    future = d.request("r-1", deadline=when)
    assert wait_for(lambda: d.lines("owner1", "handle"), LONG)
    assert d.collector.requests()[0]["deadline"] == utc_text(when)
    assert d.lines("owner1", "handle")[0][8] == when.isoformat()
    d.clock.step(9.875)
    d.pm._call(d.pm._expire_due)
    assert not future.done()
    d.clock.step(0.001)
    d.pm._call(d.pm._expire_due)
    assert (future.result(LONG).outcome, future.result(LONG).reason) == ("timeout", "taken")


def test_deadline_kept_unchanged(desk):
    """TEST-REQREP-DEADLINE-KEPT-UNCHANGED."""
    check_deadline_kept(desk())


def test_scen_deadline_kept_unchanged(desk):
    """SCEN-REQREP-DEADLINE-KEPT-UNCHANGED."""
    check_deadline_kept(desk())


def test_two_askers_one_id_children(desk):
    """TEST-REQREP-TWO-ASKERS-ONE-ID: two plug-ins that send the same request_id."""
    d = desk()
    d.add("owner1", {"answers": [VERB]}, mode="answer")
    d.add("asker1", {"asks": [VERB]})
    d.add("asker2", {"asks": [VERB]})
    say_request(d, "asker1", "same")
    say_request(d, "asker2", "same")
    assert wait_for(lambda: replies(d, "asker1") and replies(d, "asker2"), LONG)
    d.settle()
    for domain in ("asker1", "asker2"):
        (m,) = replies(d, domain)
        assert (m["outcome"], m["to"]) == ("answer", f"plugin:{domain}")
    assert len(d.lines("owner1", "handle")) == 2


def test_outcome_text_reaches_the_child(desk):
    """SCHEMA-REQREP-OUTCOMES text-rule: the child library's text is the same constant."""
    d = desk()
    d.add("asker1", {"asks": ["nobody"]})
    tag = d.do("asker1", ask={"verb": "nobody", "payload": {}, "within_s": 30})
    out = d.outcome("asker1", tag)
    assert out[2:4] == ["refusal", "unknown-verb"]
    assert out[7] == SPEC_TEXTS["refusal", "unknown-verb"]
    assert Outcome.of("x", "refusal", "unknown-verb").text == out[7]
