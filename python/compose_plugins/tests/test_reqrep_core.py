"""Request and reply, layer 1 ([SPEC:REQREP-REQUEST-REPLY]): the host role in ONE process.

Each test is named as its node in the spec (a TEST node by its own name, a SCEN node as
``test_scen_<its id>``). Each check of a refusal is a function of its own, ``check_*``, so that
``test_reqrep_negative_controls.py`` can run it again with a planted fault and see it go red.
The witness of "on the bus" is the COLLECTOR (reqrep_helpers).
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from datetime import timedelta

import pytest

from compose_plugins import reqhost
from compose_plugins.requests import (FAILED_TEXT, TEXTS, Asker, Outcome, RequestHost,
                                      json_size, request_namespace, utc_text)
from reqrep_helpers import (DROP, LONG, T0, VERB, Bench, Clock, TOwner, asked, bounded_by_control,
                            control_s, same_cost)
from wave2_helpers import TestHost, wait_for

NS = request_namespace(VERB)
SPEC_TEXTS = {   # SCHEMA-REQREP-OUTCOMES, typed from the spec, byte for byte
    ("refusal", "not-delivered"): "The request did not reach its owner. It is safe to send it again.",
    ("refusal", "busy"): "The owner has too many requests waiting. It is safe to send it again later.",
    ("refusal", "down"): "The owner is not running. Do not send it again until the owner is up; read its state first.",
    ("timeout", "taken"): "The request was sent and no answer came by the deadline. It may have been applied. Do not send it again; read its effect first.",
    ("failed", "owner-error"): "The owner took the request and reported a failure. It may have been partly applied. Do not send it again; read its effect first.",
    ("failed", "owner-stopped"): "The owner took the request and reported a failure. It may have been partly applied. Do not send it again; read its effect first.",
    ("refusal", "unknown-verb"): "No plug-in or host answers this verb. Check the verb name; sending it again will not help.",
    ("refusal", "not-allowed"): "Your consent does not cover this verb. Only the operator can grant it. Stop and ask the operator.",
    ("refusal", "unstamped"): "The host did not stamp this request, so it is not answered. You cannot repair your own identity. Stop and report it to the operator.",
    ("refusal", "bad-request"): "The request breaks the rules of its fields. Fix the request before sending it again.",
}


@pytest.fixture
def bench():
    made = []

    def make(**kw) -> Bench:
        made.append(Bench(**kw))
        return made[-1]
    yield make
    for one in made:
        one.close()


def result(future: Future) -> Outcome:
    return future.result(LONG)


# --------------------------------------------------------------------------- #
# The collector's own negative control
# --------------------------------------------------------------------------- #
def test_collector_sees_a_message(bench):
    """CMP-REQREP-TEST-SEAMS fixture-collector: red when the collector records none of an allowed
    request, since a collector that records nothing would pass every "never seen" test."""
    b = bench()
    b.owner()
    b.allow()
    assert result(b.request("r-1")).outcome == "answer"
    assert len(b.collector.requests()) == 1
    assert len(b.collector.heard) == 1


# --------------------------------------------------------------------------- #
# IF-REQREP-WIRE
# --------------------------------------------------------------------------- #
def test_inprocess_reply_not_published(bench):
    """TEST-REQREP-INPROCESS-REPLY-PUBLISHED."""
    b = bench()
    b.owner()
    b.allow()
    threads = []
    futures = [b.request("r-1"), b.request("r-2", verb="nobody_owns_it")]
    for f in futures:
        f.add_done_callback(lambda _f: threads.append(threading.current_thread()))
    outcomes = [result(f) for f in futures]
    assert [o.outcome for o in outcomes] == ["answer", "refusal"]
    assert wait_for(lambda: len(threads) == 2, LONG)
    # a callback added before the end runs on the thread that resolved the future
    assert all(t is b.host.dispatch_thread for t in threads) or all(
        t is threading.current_thread() for t in threads[1:])
    assert not [n for n, _ in b.collector.seen if n.startswith("replies/")]


def test_scen_reply_to_an_in_process_asker(bench):
    """SCEN-REQREP-REPLY-TO-AN-IN-PROCESS-ASKER: the host resolves the future on its dispatch
    thread, and no message is on any replies/* name."""
    b = bench()
    b.owner()
    b.allow()
    seen = []
    resolved = threading.Event()
    future = b.request("r-1")
    future.add_done_callback(lambda f: (seen.append(threading.current_thread()), resolved.set()))
    assert result(future).payload == {"ok": True, "rid": "r-1"}
    assert resolved.wait(LONG)
    assert seen[0] in (b.host.dispatch_thread, threading.current_thread())
    assert not [n for n, _ in b.collector.seen if n.startswith("replies/")]


# --------------------------------------------------------------------------- #
# REQ-REQREP-STAMPING
# --------------------------------------------------------------------------- #
def check_forged_stamp_unstamped(b: Bench) -> None:
    owner = b.owner()
    b.allow()
    raw = b.raw()
    raw.send("r-1", stamped_by="harness:agent-7")         # its own, and true
    raw.send("r-2", bus_id="bus-main")
    raw.send("r-3", reply_to="replies/plugin/printer")
    b.settle()
    assert raw.outcomes() == [("refusal", "unstamped")] * 3
    assert all(m["text"] == SPEC_TEXTS["refusal", "unstamped"] for m in raw.got)
    assert all(m["reply_to"] == "replies/harness/agent-7" for m in raw.got)
    assert not b.collector.requests() and not b.collector.on("replies/plugin/printer")
    assert not owner.handled and b.host.counts()["unstamped"] == 3


def test_scen_stamp_written_by_the_asker(bench):
    """SCEN-REQREP-STAMP-WRITTEN-BY-THE-ASKER (a peer inside the host; the child half is in
    test_reqrep_children)."""
    check_forged_stamp_unstamped(bench())


def check_stamp_before_bounds(b: Bench) -> None:
    b.owner()
    raw = b.raw()
    raw.send("r-1", stamped_by="plugin:printer", deadline=T0 - timedelta(milliseconds=1))
    raw.send("r" * 65, stamped_by="plugin:printer")
    b.settle()
    assert raw.outcomes() == [("refusal", "unstamped")]
    assert b.host.counts()["no-reply"] == 1


def test_stamp_before_bounds(bench):
    """TEST-REQREP-STAMP-BEFORE-BOUNDS."""
    check_stamp_before_bounds(bench())


def test_scen_stamp_and_a_bad_field(bench):
    """SCEN-REQREP-STAMP-AND-A-BAD-FIELD."""
    check_stamp_before_bounds(bench())


def check_stamp_id_alphabet(b: Bench) -> None:
    owner = b.owner()
    b.allow()
    for forged in ("bridge:b1", "bridge:b1 for plugin:printer"):
        raw = b.raw()
        raw.send("r-1", stamped_by=forged)
        b.settle()
        assert raw.outcomes() == [("refusal", "unstamped")]
        assert owner.take(dict(asked("r-9"), stamped_by=forged, bus_id="bus-main",
                               reply_to="replies/bridge/b1")) is None
    assert owner.counts()["unstamped"] == 2 and not owner.handled
    for bad in ("harness:" + "a" * 65, "harness:a/b", "harness:", "harness:-a"):
        assert result(b.request("r-1", carrier=bad)).reason == "unstamped"
    fits = "harness:" + "a" * 64
    assert result(b.request("r-2", carrier=fits)).outcome == "answer"
    assert owner.handled[-1].stamped_by == fits
    assert b.host.counts()["unstamped"] == 6
    assert {m["stamped_by"] for m in b.collector.requests()} == {fits}


def test_stamp_id_alphabet(bench):
    """TEST-REQREP-STAMP-ID-ALPHABET."""
    check_stamp_id_alphabet(bench())


def test_scen_bridge_form_stamp_on_a_request(bench):
    """SCEN-REQREP-BRIDGE-FORM-STAMP-ON-A-REQUEST, the half of this build: neither form passes
    the strict check at a host (from a carried peer) and the owner's library drops and counts
    both lines. The half that ARRIVES over the bus transport is the cross-process part."""
    b = bench()
    owner = b.owner()
    b.allow()
    for forged in ("bridge:b1 for plugin:printer", "bridge:b1"):
        owner.take(dict(asked("r-1"), stamped_by=forged, bus_id="bus-main", reply_to="x"))
        raw = b.raw()
        raw.send("r-2", stamped_by=forged)
        b.settle()
        assert raw.outcomes() == [("refusal", "unstamped")]
    assert owner.counts()["unstamped"] == 2 and not owner.handled
    assert not b.collector.requests()


def test_unknown_fields_are_not_published(bench):
    """TEST-REQREP-UNKNOWN-FIELDS-PUBLISHED."""
    b = bench()
    owner = b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    raw.send("r-1", extra={"x": 1})
    raw.send("r-2", origin_stamp="plugin:printer")
    raw.send("r-3", far_outcome="answer")
    b.wait_handled(owner, 1)
    b.settle()
    on_bus = b.collector.requests()
    assert [m["request_id"] for m in on_bus] == ["r-1", "r-2", "r-3"]
    assert not {"extra", "origin_stamp", "far_outcome"} & {k for m in on_bus for k in m}
    assert all("bridge" not in m["stamped_by"] for m in on_bus)
    relay = b.host.carry("host:main")
    relay.publish("replies/harness/agent-7", {"v": 1, "request_id": "r-1", "to": "harness:agent-7",
                                              "verb": VERB, "outcome": "relay", "far_outcome": "x"})
    b.settle()
    assert raw.outcomes() == [("failed", "owner-error")]
    assert b.host.counts()["answers-refused"] == 1
    owner.release.set()


def test_scen_reserved_bridge_names_ignored(bench):
    """SCEN-REQREP-RESERVED-BRIDGE-NAMES-IGNORED."""
    b = bench()
    owner = b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    raw.send("r-1", origin_stamp="plugin:printer", far_outcome="answer")
    b.wait_handled(owner, 1)
    b.settle()
    (msg,) = b.collector.requests()
    assert "origin_stamp" not in msg and "far_outcome" not in msg
    assert msg["stamped_by"] == "harness:agent-7"
    b.host.carry("host:main").publish(raw.link.reply_to, {
        "v": 1, "request_id": "r-1", "to": "harness:agent-7", "verb": VERB, "outcome": "relay"})
    b.settle()
    assert raw.outcomes() == [("failed", "owner-error")]
    assert not [v for n, v in b.collector.seen if n.startswith("replies/")]
    owner.release.set()


def check_owner_library_drops_unstamped(owner: TOwner) -> None:
    for missing in ("stamped_by", "bus_id", "reply_to"):
        body = dict(asked("r-1"), stamped_by="plugin:asker", bus_id="bus-main",
                    reply_to="replies/plugin/asker")
        del body[missing]
        owner.take(body)
    time.sleep(0.05)
    assert owner.counts()["unstamped"] == 3 and not owner.handled


def test_owner_library_drops_an_unstamped_request():
    """TEST-REQREP-OWNER-LIBRARY-UNSTAMPED-REQUEST: dropped, counted, never answered (the
    owner has no link here, so an answer would raise)."""
    check_owner_library_drops_unstamped(TOwner())


def test_scen_standalone_door_stamp(bench):
    """SCEN-REQREP-STANDALONE-DOOR-STAMP: a RequestHost with no PluginManager carries agent 7."""
    check_standalone_door(bench())


def check_standalone_door(b: Bench) -> None:
    owner = b.owner()
    b.allow("harness:agent-7")
    assert b.asker().ask(VERB, {"n": 1}, within_s=30).outcome == "answer"
    got = owner.handled[0]
    assert (got.stamped_by, got.bus_id, got.reply_to, got.stamp_verified) == (
        "harness:agent-7", "bus-main", "replies/harness/agent-7", True)
    raw = b.raw()
    raw.send("r-2", stamped_by="harness:agent-7")
    raw.send("r-3", reply_to="replies/harness/agent-7")
    b.settle()
    assert raw.outcomes() == [("refusal", "unstamped")] * 2
    assert all(Outcome.from_message(m).stops for m in raw.got)
    assert [m["request_id"] for m in b.collector.requests()] == [got.request_id]
    assert len(owner.handled) == 1


def test_standalone_door_stamp(bench):
    """TEST-REQREP-STANDALONE-DOOR-STAMP."""
    check_standalone_door(bench())


def test_scen_agent_door_stamp(tmp_path):
    """SCEN-REQREP-AGENT-DOOR-STAMP: the door embedded in a host calls PluginManager.request."""
    from compose_plugins.lifecycle import PluginManager
    pm = PluginManager(TestHost(tmp_path / "state"), host_verbs=[VERB])
    b = Bench(host=pm)
    try:
        owner = b.owner()
        b.allow("harness:agent-7")
        deadline = b.clock() + timedelta(seconds=12, milliseconds=345)
        assert result(b.request("r-1", deadline=deadline)).outcome == "answer"
        got = owner.handled[0]
        assert (got.stamped_by, got.bus_id, utc_text(got.deadline)) == (
            "harness:agent-7", "test", utc_text(deadline))
        b.allowed.clear()
        refused = result(b.request("r-2"))
        assert (refused.reason, refused.stops) == ("not-allowed", True)
        assert len(owner.handled) == 1
    finally:
        pm.close()


# --------------------------------------------------------------------------- #
# REQ-REQREP-PUBLISH-GUARD (the in-process halves)
# --------------------------------------------------------------------------- #
def check_unconsented_peer(b: Bench) -> None:
    owner = b.owner()
    exact = []
    b.bus.subscribe(NS, lambda *a: exact.append(a))
    raw = b.raw()
    raw.send("r-1")
    b.settle()
    assert raw.outcomes() == [("refusal", "not-allowed")]
    assert raw.got[0]["text"] == SPEC_TEXTS["refusal", "not-allowed"]
    assert not b.collector.requests() and not b.collector.heard and not exact
    assert b.host.counts()["verbs-publishes-refused"] == 1 and not owner.handled


def test_scen_publish_without_consent_inprocess_peer(bench):
    """SCEN-REQREP-PUBLISH-WITHOUT-CONSENT, for a peer inside the host (the child half is in
    test_reqrep_children)."""
    check_unconsented_peer(bench())


def test_scen_may_ask_from_two_layers(bench):
    """SCEN-REQREP-MAY-ASK-FROM-TWO-LAYERS."""
    check_may_ask(bench().host)


def check_may_ask(host: RequestHost) -> None:
    calls = []

    def hook(layer, answer):
        def call(stamp, verb, verified):
            calls.append(layer)
            if answer == "raise":
                raise RuntimeError("the hook broke")
            return answer
        return call
    got = []
    for two, three in ((True, False), (False, True), (True, True), (None, True), (None, None)):
        host.set_may_ask(2, None if two is None else hook(2, two))
        host.set_may_ask(3, None if three is None else hook(3, three))
        calls.clear()
        got.append(host.may_ask("harness:agent-7", VERB, True))
        if two is False:
            assert calls == [2], calls                      # layer 3 is not called
        if two is not None and three is not None and two:
            assert calls == [2, 3], calls                   # layer 2 first
    assert got == [False, False, True, True, False]
    host.set_may_ask(2, hook(2, "raise"))
    host.set_may_ask(3, None)
    assert host.may_ask("harness:agent-7", VERB, True) is False
    with pytest.raises(ValueError):
        host.set_may_ask(4, None)


def test_may_ask_from_two_layers(bench):
    """TEST-REQREP-MAY-ASK-FROM-TWO-LAYERS."""
    check_may_ask(bench().host)


def test_may_ask_hook_is_given_verified_true_for_a_carried_asker(bench):
    """API-REQREP-LIBRARY ``may-ask-layers``: the host calls each hook as
    ``hook(stamped_by, verb, verified)``, and ``verified`` is True for an asker the host carries,
    the only kind of asker this core has (a harness and host code here)."""
    b = bench()
    b.owner()
    calls = []

    def hook(*args):
        calls.append(args)
        return True
    b.host.set_may_ask(3, hook)
    b.allow()                           # layer 2's hook allows every carrier of the verb
    assert result(b.request("r-1")).outcome == "answer"
    assert result(b.host.request(f"host:{b.host.name}", VERB, {}, request_id="r-2",
                                 deadline=b.clock() + timedelta(seconds=30))).outcome == "answer"
    assert calls == [("harness:agent-7", VERB, True), (f"host:{b.host.name}", VERB, True)]
    assert all(args[2] is True for args in calls)


def test_may_ask_hook_of_two_arguments_refuses(bench, caplog):
    """A hook that takes (stamped_by, verb) raises when the host calls it with three arguments, and
    a hook that raises counts as False: the request is ``not-allowed`` and the owner never sees it."""
    b = bench()
    owner = b.owner()
    b.host.set_may_ask(2, lambda stamp, verb: True)
    with caplog.at_level("WARNING", logger="compose_plugins"):
        refused = result(b.request("r-1"))
    assert (refused.outcome, refused.reason, refused.stops) == ("refusal", "not-allowed", True)
    assert not owner.handled
    assert any("may_ask hook raised" in r.getMessage() and r.exc_info
               and r.exc_info[0] is TypeError for r in caplog.records)


# --------------------------------------------------------------------------- #
# REQ-REQREP-VISIBILITY
# --------------------------------------------------------------------------- #
def check_watcher_cannot_answer(b: Bench) -> None:
    owner = b.owner(mode="block")
    b.allow()
    raw = b.raw()
    raw.send("r-1")
    b.wait_handled(owner, 1)
    collector = b.raw("harness:collector")
    collector.publish(raw.link.reply_to, {"v": 1, "request_id": "r-1", "to": "harness:agent-7",
                                          "verb": VERB, "outcome": "answer",
                                          "payload": {"forged": True}})
    b.settle()
    assert len(b.collector.requests()) == 1 and not raw.got
    assert b.host.counts()["verbs-publishes-refused"] == 1
    owner.release.set()
    assert wait_for(lambda: raw.got, LONG)
    b.settle()
    assert raw.outcomes() == [("answer", None)] and raw.got[0]["payload"]["ok"] is True
    assert not b.collector.has("payload", {"forged": True})


def test_watcher_sees_request_cannot_answer(bench):
    """TEST-REQREP-WATCHER-SEES-REQUEST-ANSWER."""
    check_watcher_cannot_answer(bench())


def test_scen_collector_reads_a_request(bench):
    """SCEN-REQREP-COLLECTOR-READS-A-REQUEST."""
    check_watcher_cannot_answer(bench())


def _run_load(b: Bench) -> "tuple[list, dict]":
    owner = b.owner(mode="block")
    b.allow()
    futures = [b.request(f"r-{i}") for i in range(20)]
    b.settle()
    load = b.host.owner_load(VERB)
    owner.release.set()
    outcomes = [(o.outcome, o.reason) for o in map(result, futures)]
    return [load, outcomes], b.host.counts()


def test_watchers_do_not_change_the_queue(bench):
    """TEST-REQREP-WATCHERS-CHANGE-THE-QUEUE: 50 collectors and none."""
    quiet = bench(request_queue_limit=8)
    busy = bench(request_queue_limit=8)
    from reqrep_helpers import Collector
    for _ in range(50):
        Collector(busy.bus)
    assert _run_load(quiet) == _run_load(busy)


# --------------------------------------------------------------------------- #
# REQ-REQREP-FIELD-BOUNDS
# --------------------------------------------------------------------------- #
def _padded(size: int, rid: str = "r-pad") -> dict:
    """A message whose compact JSON is exactly ``size`` bytes, by an unknown field."""
    body = asked(rid, pad="")
    body["pad"] = "x" * (size - json_size(body))
    assert json_size(body) == size
    return body


def check_field_bounds(b: Bench) -> None:
    b.owner()
    b.allow()
    raw = b.raw()
    sent = {
        "r" * 64: {}, "ok-now": {"deadline": T0}, "ok-300": {"deadline": T0 + timedelta(seconds=300)},
        "late-1ms": {"deadline": T0 - timedelta(milliseconds=1)},
        "over-300": {"deadline": T0 + timedelta(seconds=300, milliseconds=1)},
        "pay-64k": {"payload": {"b": "x" * (65536 - 8)}},
        "pay-over": {"payload": {"b": "x" * (65537 - 8)}},
        "idem-128": {"idem_key": "k" * 128}, "idem-129": {"idem_key": "k" * 129},
        "pay-list": {"payload": [1]}, "pay-text": {"payload": "x"}, "pay-num": {"payload": 1},
        "no-v": {"v": DROP}, "no-deadline": {"deadline": DROP},
        "no-payload": {"payload": DROP},
    }
    assert json_size({"b": "x" * (65536 - 8)}) == 65536
    for rid, fields in sent.items():
        raw.send(rid, **fields)
    raw.publish(NS, asked("no-verb", verb=DROP))
    raw.publish(NS, asked("verb-other", "other_verb"))
    raw.send("r" * 65)
    raw.publish(NS, asked(DROP))
    raw.publish(NS, _padded(256 * 1024))
    raw.publish(NS, _padded(256 * 1024 + 1, "r-over"))
    b.settle()
    b.step(0)                                     # the deadline equal to now falls
    assert wait_for(lambda: len(raw.got) == len(sent) + 3, LONG), raw.outcomes()
    got = {m["request_id"]: (m["outcome"], m.get("reason")) for m in raw.got}
    bad = ("refusal", "bad-request")
    for rid in ("late-1ms", "over-300", "pay-over", "idem-129", "pay-list", "pay-text", "pay-num",
                "no-v", "no-deadline", "no-verb", "no-payload", "verb-other"):
        assert got[rid] == bad, rid
    for rid in ("r" * 64, "ok-now", "ok-300", "pay-64k", "idem-128", "r-pad"):
        assert got[rid] != bad, (rid, got[rid])
    assert "r" * 65 not in got and "r-over" not in got
    assert b.host.counts()["no-reply"] == 3


def test_request_field_bounds(bench):
    """TEST-REQREP-REQUEST-FIELD-BOUNDS."""
    check_field_bounds(bench())


def test_scen_field_at_its_limit(bench):
    """SCEN-REQREP-FIELD-AT-ITS-LIMIT."""
    check_field_bounds(bench())


def check_step_0(b: Bench) -> None:
    b.owner()
    b.allow()
    raw = b.raw()
    raw.send("r" * 65)
    raw.publish(NS, asked(DROP))
    raw.publish(NS, [asked("r-1")])
    raw.publish(NS, "not an object")
    b.settle()
    assert not raw.got and not [n for n, _ in b.collector.seen if n.startswith("replies/")]
    counts = b.host.counts()
    assert (counts["bad-request"], counts["no-reply"]) == (4, 4)


def test_step_0_sends_nothing(bench):
    """TEST-REQREP-STEP-0-SENDS-NOTHING."""
    check_step_0(bench())


def test_scen_step_0_failure(bench):
    """SCEN-REQREP-STEP-0-FAILURE."""
    check_step_0(bench())


def check_duplicate_pending(b: Bench) -> None:
    owner = b.owner(mode="block")
    b.allow()
    raw = b.raw()
    raw.send("r-1")
    b.wait_handled(owner, 1)
    raw.send("r-1")
    b.settle()
    assert raw.outcomes() == [("refusal", "bad-request")]
    assert b.host.owner_load(VERB)[0] == 1
    owner.release.set()
    assert wait_for(lambda: len(raw.got) == 2, LONG)
    assert raw.outcomes()[1] == ("answer", None) and len(owner.handled) == 1


def test_duplicate_pending_id_is_bad_request(bench):
    """TEST-REQREP-DUPLICATE-PENDING-ID-BAD-REQUEST."""
    check_duplicate_pending(bench())


# --------------------------------------------------------------------------- #
# REQ-REQREP-ENDINGS
# --------------------------------------------------------------------------- #
class Toggle(RequestHost):
    """A host whose one owner can be shown as not running (the ``down`` step)."""
    up = True

    def _owner_of(self, verb):
        peer, running = super()._owner_of(verb)
        return peer, running and self.up


def check_order_no_owner(b: Bench) -> None:
    raw = b.raw()
    steps = [dict(request_id="r" * 65, stamped_by="plugin:x", deadline=T0 - timedelta(seconds=1)),
             dict(request_id="r-2", stamped_by="plugin:x", deadline=T0 - timedelta(seconds=1)),
             dict(request_id="r-3", deadline=T0 - timedelta(seconds=1)), dict(request_id="r-4")]
    for fields in steps:
        raw.link.publish(NS, asked(fields.pop("request_id"), **fields))
    b.settle()
    b.allow()
    raw.send("r-5")
    b.settle()
    assert raw.outcomes() == [("refusal", "unstamped"), ("refusal", "bad-request"),
                              ("refusal", "not-allowed"), ("refusal", "unknown-verb")]
    assert b.host.counts()["no-reply"] == 1


def test_check_order_no_owner(bench):
    """TEST-REQREP-CHECK-ORDER-NO-OWNER."""
    check_order_no_owner(bench())


def check_order_with_owner(b: Bench) -> None:
    owner = b.owner(mode="block")
    b.allow()
    raw = b.raw()
    raw.send("r-0")                              # the queue (of 1) is full
    b.wait_handled(owner, 1)
    b.host.up = False
    raw.send("r-1")
    b.settle()
    b.host.up = True
    raw.send("r-2")
    b.settle()
    owner.release.set()
    assert wait_for(lambda: len(raw.got) == 3, LONG)
    raw.send("r-3")
    assert wait_for(lambda: len(raw.got) == 4, LONG)
    assert raw.outcomes() == [("refusal", "down"), ("refusal", "busy"), ("answer", None),
                              ("answer", None)]


def test_check_order_with_owner():
    """TEST-REQREP-CHECK-ORDER-WITH-OWNER."""
    from composebus.bus import ComposeIOBus
    b = Bench(host=Toggle(ComposeIOBus(bus_id="bus-main"), name="main", request_queue_limit=1))
    try:
        check_order_with_owner(b)
    finally:
        b.close()


def test_scen_check_order_of_failures(bench):
    """SCEN-REQREP-CHECK-ORDER-OF-FAILURES (both halves)."""
    check_order_no_owner(bench())
    test_check_order_with_owner()


def check_one_ending_only(b: Bench) -> None:
    owner = b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    answer = b.host.carry("host:main")

    def reply(rid):
        answer.publish(raw.link.reply_to, {"v": 1, "request_id": rid, "to": "harness:agent-7",
                                           "verb": VERB, "outcome": "answer", "payload": {}})
    raw.send("r-1", deadline=T0 + timedelta(seconds=10))
    raw.send("r-2")
    raw.send("r-3", deadline=T0 + timedelta(seconds=10))
    b.settle()
    b.clock.step(10)                             # the step the deadline falls: both at once
    reply("r-1")
    reply("r-2")
    reply("r-2")                                 # a second answer
    b.step(5)
    reply("r-3")                                 # 5 s after its deadline
    b.settle()
    by_id = {}
    for m in raw.got:
        by_id.setdefault(m["request_id"], []).append(m["outcome"])
    assert all(len(v) == 1 for v in by_id.values()) and len(by_id) == 3, by_id
    assert by_id["r-3"] == ["timeout"]
    assert b.host.counts()["unmatched-answers"] == 2 + (by_id["r-1"] == ["timeout"])
    owner.release.set()


def test_one_ending_only(bench):
    """TEST-REQREP-ONE-ENDING-ONLY."""
    check_one_ending_only(bench())


def test_scen_late_and_duplicate_answers(bench):
    """SCEN-REQREP-LATE-AND-DUPLICATE-ANSWERS."""
    check_one_ending_only(bench())


def answered_control(b: Bench, verb: str = "control_verb") -> float:
    """The control of a promptness bound on a bench (class P): a request of a peer to an owner
    that answers, sent and its reply received, with nothing wrong; the best of three."""
    b.owner(verb)
    b.allow("*", verb)
    raw, n = b.raw("harness:agent-8"), iter(range(3))

    def path():
        want = len(raw.got) + 1
        raw.send(f"c-{next(n)}", verb)
        assert wait_for(lambda: len(raw.got) == want, LONG), raw.got
    return control_s(path)


def check_owner_failure(b: Bench) -> None:
    """Each owner failure ends failed(owner-error) at once: the bench's clock is frozen, so no
    deadline ends one, and the three endings are bounded by the answered control and the 1.5 s
    this test promises."""
    raw = b.raw()
    b.allow()
    for mode, verb in (("raise", "raises"), ("big", "too_big"), ("hang", "errs")):
        b.owner(verb, mode=mode)
        b.allow("*", verb)
    control = answered_control(b)
    start = time.monotonic()
    raw.send("r-1", "raises")
    raw.send("r-2", "too_big")
    raw.send("r-3", "errs")
    b.settle()
    b.host.carry("host:main").publish(raw.link.reply_to, {
        "v": 1, "request_id": "r-3", "to": "harness:agent-7", "verb": "errs", "outcome": "error"})
    assert wait_for(lambda: len(raw.got) == 3, LONG)       # no deadline can fall: the bench's clock is frozen
    bounded_by_control(time.monotonic() - start, control, 1.0 + 0.5, "the owner-error endings")
    outs = [Outcome.from_message(m) for m in raw.got]
    assert {(o.outcome, o.reason, o.reached, o.stops, o.text) for o in outs} == {
        ("failed", "owner-error", True, False, FAILED_TEXT)}
    assert b.host.counts()["failed-taken"] == 3
    assert not [v for n, v in b.collector.seen if isinstance(v, dict) and v.get("outcome") == "error"]


def test_owner_failure_is_failed_taken(bench):
    """TEST-REQREP-OWNER-FAILURE-FAILED-TAKEN (the in-process owner; the child's 65,537 bytes
    answer is in test_reqrep_children)."""
    b = bench()
    check_owner_failure(b)
    owner = b.host._owners  # noqa: F841 - the owners are the host's peers
    assert "handler-raised" not in b.host.counts()


def check_unmatched(b: Bench) -> None:
    owner = b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    other = b.raw("harness:other")
    voice = b.host.carry("host:main")

    def answer(rid, to="harness:agent-7"):
        voice.publish(raw.link.reply_to, {"v": 1, "request_id": rid, "to": to, "verb": VERB,
                                          "outcome": "answer", "payload": {"rid": rid}})
    raw.send("r-1", deadline=T0 + timedelta(seconds=5))
    raw.send("r-2")
    b.wait_handled(owner, 1)
    answer("never-asked")
    answer("r-2", to="harness:other")
    b.step(5)                                    # r-1 ends at its deadline
    answer("r-1")
    answer("r-2")
    answer("r-2")
    b.settle()
    assert raw.outcomes() == [("timeout", "taken"), ("answer", None)]
    assert not other.got
    assert b.host.counts()["unmatched-answers"] == 4
    owner.release.set()


def test_unmatched_answer(bench):
    """TEST-REQREP-UNMATCHED-ANSWER."""
    check_unmatched(bench())


def check_other_reply_namespace(b: Bench) -> None:
    b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    other = b.raw("harness:other")
    raw.send("r-1")
    b.settle()
    voice = b.host.carry("host:main")
    msg = {"v": 1, "request_id": "r-1", "to": "harness:agent-7", "verb": VERB,
           "outcome": "answer", "payload": {}}
    voice.publish(other.link.reply_to, msg)
    b.settle()
    assert not other.got and not raw.got and b.host.counts()["unmatched-answers"] == 1
    assert b.host.owner_load(VERB)[0] == 1
    voice.publish(raw.link.reply_to, msg)
    voice.publish(raw.link.reply_to, msg)
    b.settle()
    assert raw.outcomes() == [("answer", None)]


def test_answer_on_another_reply_namespace(bench):
    """TEST-REQREP-ANSWER-ON-ANOTHER-REPLY-NAMESPACE."""
    check_other_reply_namespace(bench())


def test_guard_runs_at_the_grants_place(bench):
    """TEST-REQREP-GUARD-RUNS-AT-THE-GRANTS-PLACE (a peer without the grant)."""
    b = bench()
    b.owner()
    raw = b.raw()
    raw.send("r-1", deadline=T0 - timedelta(milliseconds=1))
    raw.send("r-2", stamped_by="plugin:printer")
    raw.send("r-3")
    b.settle()
    assert raw.outcomes() == [("refusal", "bad-request"), ("refusal", "unstamped"),
                              ("refusal", "not-allowed")]
    assert not b.collector.requests()


# --------------------------------------------------------------------------- #
# REQ-REQREP-TAKEN, REQ-REQREP-DEADLINE-OUTCOMES (in-process)
# --------------------------------------------------------------------------- #
def test_in_process_owner_takes_at_once(bench):
    """TEST-REQREP-IN-PROCESS-OWNER-TAKES-AT-ONCE."""
    b = bench()
    owner = b.owner(mode="hang")
    b.allow()
    futures = [b.request(f"r-{i}", deadline=T0 + timedelta(seconds=1 + i)) for i in range(3)]
    b.settle()
    for _ in range(3):
        b.step(1)
    assert [(o.outcome, o.reason) for o in map(result, futures)] == [("timeout", "taken")] * 3
    owner.release.set()


class _Silent:
    """A link to a host that never answers."""

    reply_to = "replies/plugin/asker"

    def __init__(self):
        self.listener = None

    def publish(self, namespace, body):
        self.sent = body

    def listen(self, namespace, callback):
        self.listener = callback


def check_asker_local_timeout() -> None:
    link, clock = _Silent(), Clock()
    asker = Asker(link)
    asker.wall = clock
    got = []
    t = threading.Thread(target=lambda: got.append(asker.ask(VERB, {}, within_s=1)))
    t.start()
    assert wait_for(lambda: hasattr(link, "sent"), LONG)
    clock.step(1 + 1.9)
    time.sleep(0.2)
    assert not got
    clock.step(0.1)
    t.join(LONG)
    assert [(o.outcome, o.reason, o.reached) for o in got] == [("timeout", "taken", True)]
    link.listener({"v": 1, "request_id": link.sent["request_id"], "to": "plugin:asker",
                   "stamped_by": "host:main", "outcome": "answer", "payload": {}})
    assert len(got) == 1 and asker.counts()["dropped-later"] == 1


def test_asker_local_timeout():
    """TEST-REQREP-ASKER-LOCAL-TIMEOUT."""
    check_asker_local_timeout()


def test_scen_host_silent_at_deadline():
    """SCEN-REQREP-HOST-SILENT-AT-DEADLINE."""
    check_asker_local_timeout()


def test_unknown_is_taken(bench):
    """TEST-REQREP-UNKNOWN-TAKEN: the host's link ends between the write and the reply and the
    host restarts; the asker ends its own call at deadline + reply_grace_s as timeout(taken)."""
    b = bench()
    owner = b.owner(mode="hang")
    b.allow()
    asker = b.asker()
    got = []
    t = threading.Thread(target=lambda: got.append(asker.ask(VERB, {}, within_s=1)))
    t.start()
    b.wait_handled(owner, 1)
    b.host.close()                               # the host ends: nothing it held survives
    b.clock.step(2.9)
    time.sleep(0.2)
    assert not got
    b.clock.step(0.1)
    t.join(LONG)
    assert [(o.outcome, o.reason) for o in got] == [("timeout", "taken")]
    owner.release.set()


# --------------------------------------------------------------------------- #
# REQ-REQREP-STOPS
# --------------------------------------------------------------------------- #
def test_stops():
    """TEST-REQREP-STOPS."""
    outcomes = [Outcome.of("r", "answer", payload={})] + [Outcome.of("r", k, r) for k, r in TEXTS]
    assert len(outcomes) == 11 and len({(o.outcome, o.reason) for o in outcomes}) == 11
    assert {(o.outcome, o.reason) for o in outcomes if o.stops} == {
        ("refusal", "not-allowed"), ("refusal", "unstamped")}
    for key, text in SPEC_TEXTS.items():
        assert TEXTS[key] == text
    texts = [t for k, t in TEXTS.items() if k[0] != "failed"] + [FAILED_TEXT]
    assert len(set(texts)) == len(texts)         # the two reasons of failed share ONE text


def test_scen_stop_and_not_stop():
    """SCEN-REQREP-STOP-AND-NOT-STOP."""
    test_stops()
    assert not Outcome.of("r", "failed", "owner-stopped").stops


def test_texts_are_fixed(bench):
    """TEST-REQREP-TEXTS-FIXED."""
    b = bench()
    b.allow("*", "verb_a")
    b.allow("*", "verb_b")
    raw = b.raw()
    raw.send("r-1", "verb_a")
    raw.send("other-2", "verb_b")
    b.settle()
    assert raw.outcomes() == [("refusal", "unknown-verb")] * 2
    assert raw.got[0]["text"] == raw.got[1]["text"] == SPEC_TEXTS["refusal", "unknown-verb"]


def test_timeout_and_failed_are_never_a_plain_refusal(bench):
    """TEST-REQREP-TIMEOUT-AND-FAILED-A-PLAIN-REFUSAL."""
    b = bench()
    b.owner(mode="hang")
    b.owner("raises", mode="raise")
    b.allow()
    b.allow("*", "raises")
    raw = b.raw()
    raw.send("r-1", deadline=T0 + timedelta(seconds=1))
    raw.send("r-2", "raises")
    raw.send("r-3", "nobody")
    b.settle()
    b.step(1)
    assert wait_for(lambda: len(raw.got) == 3, LONG)
    for m in raw.got:
        o = Outcome.from_message(m)
        if m["outcome"] in ("timeout", "failed"):
            assert m.get("reached") is True and o.reached and o.outcome != "refusal"
        else:
            assert "reached" not in m and not o.reached


# --------------------------------------------------------------------------- #
# REQ-REQREP-OWNER-DEDUPE
# --------------------------------------------------------------------------- #
def check_repeat(b: Bench) -> None:
    owner = b.owner(mode="block")
    b.allow()
    asker = b.asker()
    got = []
    first = threading.Thread(target=lambda: got.append(asker.ask(
        VERB, {"n": 1}, within_s=1.0, request_id="rep-1", idem_key="k-1")))
    first.start()
    b.wait_handled(owner, 1)
    b.step(1)
    first.join(LONG)
    assert (got[0].outcome, got[0].reason) == ("timeout", "taken")
    second = threading.Thread(target=lambda: got.append(asker.ask(
        VERB, {"n": 1}, within_s=5.0, request_id="rep-2", idem_key="k-1")))
    second.start()
    b.settle()
    raw = b.host.carry("harness:agent-7")
    dup = []
    raw.listen(raw.reply_to, dup.append)        # the same peer: a request_id still pending
    raw.publish(NS, asked("rep-2"))
    b.settle()
    assert [(m["outcome"], m["reason"]) for m in dup if m["request_id"] == "rep-2"] == [
        ("refusal", "bad-request")]
    owner.release.set()
    second.join(LONG)
    assert [r.request_id for r in owner.handled] == ["rep-1", "rep-2"]
    assert owner.handled[1].idem_key == "k-1" and not owner.overlap
    assert got[1].outcome == "answer" and got[1].payload["rid"] == "rep-2"


def test_repeat_reaches_the_owner(bench):
    """TEST-REQREP-REPEAT-REACHES-THE-OWNER."""
    check_repeat(bench())


def test_scen_repeat_reaches_the_owner(bench):
    """SCEN-REQREP-REPEAT-REACHES-THE-OWNER."""
    check_repeat(bench())


def check_earlier_attempt(b: Bench) -> None:
    b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    voice = b.host.carry("host:main")
    raw.send("rep-1", deadline=T0 + timedelta(seconds=1), idem_key="k-1")
    b.settle()
    b.step(1)
    raw.send("rep-2", now=b.clock(), idem_key="k-1")
    b.settle()

    def answer(rid, **more):
        voice.publish(raw.link.reply_to, {"v": 1, "request_id": rid, "to": "harness:agent-7",
                                          "verb": VERB, "outcome": "answer",
                                          "payload": {"rid": rid}, **more})
    answer("rep-1")
    answer(7)
    answer("rep-2", to=["harness:agent-7"])
    b.settle()
    assert raw.outcomes() == [("timeout", "taken")] and b.host.owner_load(VERB)[0] == 1
    answer("rep-2")
    b.settle()
    assert raw.outcomes() == [("timeout", "taken"), ("answer", None)]
    assert raw.got[1]["payload"] == {"rid": "rep-2"}
    assert b.host.counts()["unmatched-answers"] == 3


def test_earlier_attempt_answer_matches_nothing(bench):
    """TEST-REQREP-EARLIER-ATTEMPT-ANSWER."""
    check_earlier_attempt(bench())


def test_scen_earlier_attempt_answer(bench):
    """SCEN-REQREP-EARLIER-ATTEMPT-ANSWER."""
    check_earlier_attempt(bench())


def test_two_askers_one_id(bench):
    """TEST-REQREP-TWO-ASKERS-ONE-ID (two carried peers; two plug-in children are in
    test_reqrep_children)."""
    b = bench()
    owner = b.owner()
    b.allow()
    one, two = b.raw("harness:one"), b.raw("harness:two")
    one.send("same")
    two.send("same")
    assert wait_for(lambda: one.got and two.got, LONG)
    assert one.outcomes() == two.outcomes() == [("answer", None)]
    assert {r.stamped_by for r in owner.handled} == {"harness:one", "harness:two"}


# --------------------------------------------------------------------------- #
# REQ-REQREP-COMMAND-NAMESPACES, REQ-REQREP-REQUEST-VS-STATE
# --------------------------------------------------------------------------- #
def check_request_is_a_bus_message(b: Bench) -> None:
    b.owner(mode="hang")
    b.allow("harness:agent-7")
    raw = b.raw()
    raw.send("r-1", idem_key="k.1")
    b.raw("harness:nobody").send("r-2")
    b.settle()
    (msg,) = b.collector.requests()
    assert msg == {"v": 1, "request_id": "r-1", "deadline": utc_text(T0 + timedelta(seconds=300)),
                   "verb": VERB, "payload": {}, "idem_key": "k.1", "stamped_by": "harness:agent-7",
                   "bus_id": "bus-main", "reply_to": "replies/harness/agent-7"}


def test_request_is_a_bus_message(bench):
    """TEST-REQREP-REQUEST-A-BUS-MESSAGE."""
    check_request_is_a_bus_message(bench())


def check_no_stream(b: Bench) -> None:
    b.owner(mode="hang")
    b.allow()
    asker = b.asker()
    got = []
    t = threading.Thread(target=lambda: got.append(asker.ask(VERB, {}, within_s=30,
                                                             request_id="r-1")))
    t.start()
    assert wait_for(lambda: b.host.owner_load(VERB)[0] == 1, LONG)
    voice = b.host.carry("host:main")
    for n in (1, 2):
        voice.publish("replies/harness/agent-7", {"v": 1, "request_id": "r-1",
                                                  "to": "harness:agent-7", "verb": VERB,
                                                  "outcome": "answer", "payload": {"n": n}})
    t.join(LONG)
    b.settle()
    assert [o.payload for o in got] == [{"n": 1}]
    assert b.host.counts()["unmatched-answers"] == 1 and asker.counts()["dropped-later"] == 0


def test_no_stream(bench):
    """TEST-REQREP-NO-STREAM."""
    check_no_stream(bench())


def test_scen_one_ask_one_outcome(bench):
    """SCEN-REQREP-ONE-ASK-ONE-OUTCOME."""
    check_no_stream(bench())


# --------------------------------------------------------------------------- #
# REQ-REQREP-OWNER-QUEUE (in-process owner)
# --------------------------------------------------------------------------- #
def check_busy_by_count(b: Bench) -> None:
    """The 257th request is refused busy at once: bounded by the control, the same send and decision
    with room in the queue (the first three of the 256), and the 1 s this test promises."""
    b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    n = iter(range(3))
    control = control_s(lambda: (raw.send(f"r-{next(n):04d}"), b.settle()))
    for i in range(3, 256):
        raw.send(f"r-{i:04d}")
    b.settle()
    assert b.host.owner_load(VERB)[0] == 256 and not raw.got
    start = time.monotonic()
    raw.send("r-0256")
    b.settle()                                  # decided on the dispatch thread
    bounded_by_control(time.monotonic() - start, control, 1.0, "refusal(busy)")
    assert raw.outcomes() == [("refusal", "busy")] and b.host.owner_load(VERB)[0] == 256


def test_busy_by_count(bench):
    """TEST-REQREP-BUSY-BY-COUNT."""
    b = bench()
    check_busy_by_count(b)
    b.host._owners[VERB]                          # noqa: B018 - still owned
    next(iter(b.host._owners.values()))


def test_scen_queue_full_by_count(bench):
    """SCEN-REQREP-QUEUE-FULL-BY-COUNT."""
    check_busy_by_count(bench())


def _line_pad(b: Bench, raw, rid: str) -> int:
    """fixture-line-length: the line the host writes for a payload of {} (its weight)."""
    before = b.host.owner_load(VERB)[1]
    raw.send(rid)
    b.settle()
    return b.host.owner_load(VERB)[1] - before


def check_busy_by_weight(b: Bench, last: "int | None" = None) -> list:
    owner = b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    base = _line_pad(b, raw, "r-0000")
    owner.release.set()                          # not hung yet: answer the measuring request
    assert wait_for(lambda: raw.got, LONG)
    owner.release.clear()
    raw.got.clear()
    owner.mode = "hang"
    pad = 65536 - base - len('"p":""')           # {"p": "..."} for {} adds the key and quotes
    count = 64 if last is None else 63
    for i in range(1, count + 1):
        raw.send(f"r-{i:04d}", payload={"p": "x" * pad})
    b.settle()
    if last is not None:
        raw.send("r-last", payload={"p": "x" * (pad + last - 65536 + len("r-0000") - len("r-last"))})
    else:
        raw.send("r-0065", payload={"p": "x" * pad})
    b.settle()
    return [raw.outcomes(), b.host.owner_load(VERB)]


def test_busy_by_weight(bench):
    """TEST-REQREP-BUSY-BY-WEIGHT."""
    outcomes, load = check_busy_by_weight(bench())
    assert outcomes == [("refusal", "busy")] and load == (64, 4_194_304)


def test_scen_queue_full_by_weight(bench):
    """SCEN-REQREP-QUEUE-FULL-BY-WEIGHT."""
    outcomes, load = check_busy_by_weight(bench())
    assert outcomes == [("refusal", "busy")] and load == (64, 64 * 65536)
    outcomes, load = check_busy_by_weight(bench(), last=65537)
    assert outcomes == [("refusal", "busy")]
    outcomes, load = check_busy_by_weight(bench(), last=65536)
    assert outcomes == [] and load == (64, 4_194_304)


def test_busy_by_weight_edge(bench):
    """TEST-REQREP-BUSY-BY-WEIGHT-EDGE."""
    outcomes, load = check_busy_by_weight(bench(), last=65537)
    assert outcomes == [("refusal", "busy")] and load == (63, 63 * 65536)
    outcomes, load = check_busy_by_weight(bench(), last=65536)
    assert outcomes == [] and load == (64, 4_194_304)


def _time_refusals(b: Bench, waiting: int) -> float:
    b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    for i in range(waiting):
        raw.send(f"w-{i}")
    b.settle()
    start = time.perf_counter()
    for i in range(4000):
        raw.send(f"x-{i}")
    b.settle()
    took = time.perf_counter() - start
    assert len(raw.got) == 4000 and set(raw.outcomes()) == {("refusal", "busy")}
    return took


def test_a_put_into_a_full_queue_costs_the_same(bench):
    """TEST-REQREP-A-PUT-INTO-A-FULL-QUEUE-COSTS-THE-SAME."""
    many = min(_time_refusals(bench(), 256) for _ in range(3))      # the best of three of each: a
    few = min(_time_refusals(bench(request_queue_limit=8), 8) for _ in range(3))   # busy machine
    same_cost(many, few)                                            # slows one run, not all three


# --------------------------------------------------------------------------- #
# REQ-REQREP-BRIDGES principle 3 (in-process owner)
# --------------------------------------------------------------------------- #
def test_deadline_kept_unchanged_inprocess(bench):
    """TEST-REQREP-DEADLINE-KEPT-UNCHANGED, for an in-process owner (the child is in
    test_reqrep_children)."""
    b = bench()
    owner = b.owner(mode="hang")
    b.allow()
    d = T0 + timedelta(seconds=7, milliseconds=123)
    future = b.request("r-1", deadline=d)
    b.settle()
    b.wait_handled(owner, 1)        # the owner's worker, not the dispatch thread, calls handle
    assert b.collector.requests()[0]["deadline"] == "2026-12-24T12:00:07.123Z"
    assert utc_text(owner.handled[0].deadline) == "2026-12-24T12:00:07.123Z"
    b.step(7.122)
    assert not future.done()
    b.step(0.001)
    assert (result(future).outcome, result(future).reason) == ("timeout", "taken")
    owner.release.set()


# --------------------------------------------------------------------------- #
# The library's own refusals (API-REQREP-LIBRARY ``refusals``)
# --------------------------------------------------------------------------- #
def test_library_refuses_before_sending(bench):
    b = bench()
    asker = b.asker()
    for kw in ({"within_s": 0}, {"within_s": 301}, {"request_id": "r" * 65},
               {"idem_key": "k" * 129}):
        with pytest.raises(ValueError):
            asker.ask(VERB, {}, **kw)
    for verb, payload in (("Bad Verb", {}), (VERB, [1]), (VERB, {"b": "x" * 65536})):
        with pytest.raises(ValueError):
            asker.ask(verb, payload)
    with pytest.raises(ValueError):
        RequestHost(None, name="a b")
    with pytest.raises(ValueError):
        RequestHost(None, name="main", host_verbs=["a.b.c"])
    with pytest.raises(ValueError):
        RequestHost(None, name="main", request_queue_limit=0)
    with pytest.raises(TypeError):
        RequestHost(None, name="main", queue_bytes=1)
    assert not b.collector.seen


def test_dispatch_thread_is_one(bench):
    """IF-REQREP-WIRE dispatch: the property gives the same one thread each time."""
    b = bench()
    assert b.host.dispatch_thread is b.host.dispatch_thread
    assert reqhost.HOST_COUNTERS[-1] == "claimed-requests"


def check_oversize_answer(b: Bench) -> None:
    b.owner(mode="hang")
    b.allow()
    raw = b.raw()
    raw.send("r-1")
    raw.send("r-2")
    b.settle()
    voice = b.host.carry("host:main")
    for rid, size in (("r-1", 65536), ("r-2", 65537)):
        voice.publish(raw.link.reply_to, {"v": 1, "request_id": rid, "to": "harness:agent-7",
                                          "verb": VERB, "outcome": "answer",
                                          "payload": {"b": "x" * (size - 8)}})
    b.settle()
    assert raw.outcomes() == [("answer", None), ("failed", "owner-error")]
    counts = b.host.counts()
    assert (counts["answers-refused"], counts["failed-taken"]) == (1, 1)


def test_scen_oversize_owner_answer_inprocess(bench):
    """SCEN-REQREP-OVERSIZE-OWNER-ANSWER, from an owner inside the host (the child is in
    test_reqrep_children)."""
    check_oversize_answer(bench())


def check_no_value_kept(b: Bench) -> None:
    b.owner()
    b.allow()
    raw = b.raw()
    raw.send("r-1")
    assert wait_for(lambda: raw.got, LONG)
    assert b.collector.requests()
    assert b.bus.get_state(NS) is None
    ns = b.bus.get_namespace(NS)
    assert (ns.command, ns.keeps_value) == (True, False)


def test_request_namespace_keeps_no_value(bench):
    """REQ-REQREP-COMMAND-NAMESPACES: the request name, once its request is on the bus, holds
    no value (the reply half is in test_reqrep_children)."""
    check_no_value_kept(bench())


def test_request_namespace_keeps_no_value_when_a_subscriber_raises(bench):
    """REQ-REQREP-COMMAND-NAMESPACES with an exact subscriber on the host's bus that raises on the
    request name: each request still leaves nothing readable there, stamps included, and none is
    handed to that subscriber as the next one's old value."""
    b = bench()
    b.owner()
    b.allow()
    called = []

    def raising(name, new, old):
        called.append((new["request_id"], old))
        raise RuntimeError("a subscriber's bug")
    b.bus.subscribe(NS, raising)
    for n, rid in enumerate(("r-1", "r-2"), start=1):
        b.request(rid)
        b.settle()
        assert called == [(r, None) for r in ("r-1", "r-2")[:n]]  # handed the request, nothing old
        assert b.bus.get_state(NS) is None and b.bus.get_namespace(NS).raw_value is None


def test_a_request_whose_bus_publish_raises_ends_not_delivered_at_its_deadline(bench):
    """A stated limit of contract 0.7 (CHANGELOG, "a request whose bus publish raises"): an exact
    subscriber on the host's bus that raises on the request name makes the publish of the request
    raise. The request is not written to its owner and gets no outcome before its deadline; at the
    deadline it ends ``refusal(not-delivered)``, once, for a future of ``RequestHost.request`` and
    for an ``Asker`` through a carried link (before the Asker's own give-up), and until then it
    counts in its owner's load. Nothing else comes after."""
    b = bench()
    owner = b.owner()
    b.allow()
    called = []

    def raising(name, new, old):
        called.append(new["request_id"])
        raise RuntimeError("a subscriber's bug")
    b.bus.subscribe(NS, raising)
    future = b.request("r-1")
    b.settle()
    assert called == ["r-1"]                    # the publish was made, and raised
    assert not future.done()
    count, weight = b.host.owner_load(VERB)
    assert count == 1 and weight > 0
    b.step(299.9)
    assert not future.done()                    # nothing before the deadline
    b.step(0.1)
    assert future.done()
    ended = future.result(0)
    assert (ended.outcome, ended.reason, ended.request_id) == ("refusal", "not-delivered", "r-1")
    assert b.host.owner_load(VERB) == (0, 0) and owner.handled == []

    asker, box = b.asker(), {}
    thread = threading.Thread(target=lambda: box.setdefault(
        "o", asker.ask(VERB, {}, within_s=300, request_id="r-2")), daemon=True)
    thread.start()
    assert wait_for(lambda: called == ["r-1", "r-2"], LONG)
    b.settle()
    b.step(299.9)
    assert "o" not in box and asker.counts()["outcomes"] == 0
    b.step(0.1)
    thread.join(LONG)
    assert (box["o"].outcome, box["o"].reason) == ("refusal", "not-delivered")
    b.step(10)                                  # past the Asker's own give-up: no later ending
    got = asker.counts()
    assert (got["outcomes"], got["local-timeouts"], got["dropped-later"]) == (1, 0, 0)
    assert owner.handled == [] and b.host.owner_load(VERB) == (0, 0)
    counts = b.host.counts()
    assert counts["not-delivered"] == 2
    assert not any(counts[k] for k in ("answered", "timeout-taken", "failed-taken", "busy"))
