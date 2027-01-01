"""Layer 1's in-host core: a bounded status queue, and verb names with one dot.

The status queue. The manager's record is the authority and the tell to the host's
``publish_status`` is a notice of it. So a queued status that a newer status of the SAME state
follows at once is replaced by it (unless a start waits on it), a change between two DIFFERENT
states is never coalesced away, and each plug-in's queue holds at most ``STATUS_QUEUE_MAX`` (256)
statuses: beyond that the oldest that no start waits on is dropped. Both are counted for each
plug-in name on the manager, and a drop is logged (the first, then at most a line in ``DROP_LOG_S``
s, with the total).

Verb names. A verb name is one word, optionally followed by ONE dot and a second word
(``notify.send``), each word ``[a-z][a-z0-9_-]{0,31}``; ``requests.VERB`` is the one definition,
and every place that checks a verb checks it from there."""
from __future__ import annotations

import dataclasses
import logging
import threading
import time

import pytest
from compose_plugins import lifecycle as L
from compose_plugins import runner as R
from compose_plugins.consent import grant_problem
from compose_plugins.errors import ManifestRefused
from compose_plugins.manifest import NO_PACKAGE, schema, validate_manifest
from compose_plugins.requests import (
    VERB,
    VERB_RE,
    Owner,
    RequestHost,
    ask_problem,
    request_namespace,
    verb_of,
)
from reqrep_helpers import LONG, Desk, quiet_probes
from reqrep_helpers import VERB as DEFAULT_VERB
from wave2_helpers import told, wait_for

from conftest import valid_manifest


def _desk(tmp_path, level="inprocess", mode="silent"):
    desk = Desk(tmp_path, level=level)
    desk.add("owner", {"answers": [DEFAULT_VERB]}, mode=mode)
    return desk


def _alone(run):
    """Only the test's ticks probe ``run`` (its own poll loop is ended)."""
    quiet_probes(run)


def _quick_bound(monkeypatch, seconds):
    @dataclasses.dataclass
    class Quick(R.SubprocessPlugin):
        start_timeout: float = seconds
    monkeypatch.setattr(L, "SubprocessPlugin", Quick)


# ---- the status queue: the rule itself, on one teller of the manager's kind (its own thread) ----- #
class Held:
    """A teller with its own thread, as the manager's, whose sink holds the first status it is
    given until ``go``: what is put meanwhile waits in the queue."""

    def __init__(self):
        self.heard, self.entered, self.go = [], threading.Event(), threading.Event()
        self.teller = R.StatusTeller(self._sink, "x", thread=True)
        self.teller.put("stopped")
        assert self.entered.wait(LONG)

    def _sink(self, status):
        if not self.entered.is_set():
            self.entered.set()
            self.go.wait(LONG)
        self.heard.append(status)

    def drain(self):
        self.go.set()
        assert wait_for(lambda: not self.teller._waiting and not self.teller._telling, LONG)
        self.teller.close(1.0)
        return self.heard


def test_repeats_of_one_state_are_coalesced_and_a_change_of_state_never_is():
    """Only a status that a newer one of the same state follows at once is replaced; every change
    between states is heard, newest last."""
    held = Held()
    for s in ("running", "degraded(a)", "running", "degraded(b)", "degraded(c)", "degraded(d)",
              "stopped", "running", "running"):
        held.teller.put(s)
    assert held.drain() == ["stopped", "running", "degraded(a)", "running", "degraded(d)",
                            "stopped", "running"]
    assert (held.teller.coalesced, held.teller.dropped) == (3, 0)


def test_a_run_on_its_own_keeps_every_status():
    """The control: a run's teller without a thread (a run used on its own) coalesces nothing."""
    heard: list = []
    teller = R.StatusTeller(heard.append, "x")
    for s in ("running", "degraded(a)", "degraded(b)", "running", "running"):
        teller.put(s)
    teller.tell()
    assert heard == ["running", "degraded(a)", "degraded(b)", "running", "running"]


def test_a_status_a_start_waits_on_is_never_coalesced_or_dropped(caplog):
    """The start's own ``running`` (an item with its future) stays where it is, with its own
    outcome, behind a run of repeats and past the bound; only statuses no start waits on go."""
    from concurrent.futures import Future
    held = Held()
    teller = held.teller
    teller.put("running")
    start = Future()
    teller.put(("running", start))
    for n in range(R.STATUS_QUEUE_MAX + 50):
        teller.put(f"degraded({n})" if n % 2 else "running")
    assert len(teller._waiting) == R.STATUS_QUEUE_MAX
    assert any(type(item) is tuple and item[1] is start for item in teller._waiting)
    heard = held.drain()
    assert start.result(0) == "running"
    assert heard[-1] == f"degraded({R.STATUS_QUEUE_MAX + 49})"
    assert teller.coalesced == 1 and teller.dropped == 51
    lines = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert len(lines) == 1 and "(1 so far)" in lines[0]


def test_a_drop_is_logged_the_first_time_then_at_most_once_in_the_period_with_the_total(
        monkeypatch, caplog):
    monkeypatch.setattr(R, "DROP_LOG_S", 2.0)       # a burst takes milliseconds: 2 s is far outside it
    held = Held()
    after = []
    for burst in range(2):
        for n in range(R.STATUS_QUEUE_MAX + 20):
            held.teller.put("running" if n % 2 else f"degraded({n})")
        after.append(held.teller.dropped)
        time.sleep(2.2)                              # past the period: a load can only add to it
    held.drain()
    lines = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    print("\n" + "\n".join(lines))
    assert after == [20, 20 + R.STATUS_QUEUE_MAX + 20] and len(lines) == 2
    assert "(1 so far)" in lines[0] and "(21 so far)" in lines[1]


# ---- the status queue, through the manager -------------------------------------------------------- #
def _flap(desk, ticks, pause=0.0):
    """Tick ``ticks`` times with a health that alternates, each tick one new status; returns the
    longest queue seen after a tick."""
    run = desk.pm.running("owner")
    flip = iter(range(10 ** 7))
    run.instance.health_reason = lambda: None if next(flip) % 2 else "a"
    teller, longest = desk.pm._tellers["owner"], 0
    for _ in range(ticks):
        desk.pm.tick()
        longest = max(longest, len(teller._waiting))
        if pause:
            time.sleep(pause)
    return longest


def test_a_flapping_plugin_under_a_slow_hook_stays_within_the_bound(tmp_path, caplog):
    """Two states, alternating faster than a 20 ms hook takes them: the queue never holds more
    than 256; nothing is coalesced (each status is a change of state); the oldest are dropped and
    counted on the manager, logged once; every status is told, dropped or coalesced; the host
    hears the newest last."""
    desk = _desk(tmp_path)
    try:
        _alone(desk.pm.running("owner"))
        assert told(desk.pm, LONG)
        heard, slow = [], threading.Event()
        slow.set()

        def hook(domain, status):
            if slow.is_set():
                time.sleep(.02)
            heard.append(status)
        desk.host.publish_status = hook
        longest = _flap(desk, 3000)
        slow.clear()
        assert told(desk.pm, LONG)
        teller = desk.pm._tellers["owner"]
        dropped, coalesced = desk.pm.statuses_dropped["owner"], desk.pm.statuses_coalesced["owner"]
        print(f"\n3000 flaps under a 20 ms hook: longest queue {longest}, heard {len(heard)}, "
              f"dropped {dropped}, coalesced {coalesced}")
        assert longest <= R.STATUS_QUEUE_MAX
        assert dropped > 0 and coalesced == 0
        assert (dropped, coalesced) == (teller.dropped, teller.coalesced)
        assert len(heard) + dropped + coalesced == 3000
        assert heard[-1] == desk.pm.status("owner")
        lines = [r for r in caplog.records if "dropped" in r.getMessage()]
        assert len(lines) == 1 and lines[0].levelno == logging.WARNING
    finally:
        desk.close()


def test_a_hook_that_keeps_up_drops_nothing(tmp_path):
    """The control: a hook that keeps up hears every status, in order; nothing is dropped and
    nothing is coalesced."""
    desk = _desk(tmp_path)
    try:
        _alone(desk.pm.running("owner"))
        assert told(desk.pm, LONG)
        heard = []
        desk.host.publish_status = lambda domain, status: heard.append(status)
        _flap(desk, 1000, pause=.002)
        assert told(desk.pm, LONG)
        assert heard == ["degraded(a)" if n % 2 == 0 else "running" for n in range(1000)]
        assert desk.pm.statuses_dropped["owner"] == 0 and desk.pm.statuses_coalesced["owner"] == 0
    finally:
        desk.close()


def test_a_start_waiting_behind_a_coalescing_run_gets_its_own_outcome(tmp_path, monkeypatch):
    """The host is held in the hook on an earlier status; an enable's ``running`` is queued, then a
    run of ``degraded`` repeats after it, which coalesce. The enable still gets ITS status's own
    outcome: the hook's error on that ``running``."""
    _quick_bound(monkeypatch, 20.0)
    desk = _desk(tmp_path)
    try:
        held, go = threading.Event(), threading.Event()
        heard = []

        def hook(domain, status):
            heard.append(status)
            if status == "degraded(x)" and not held.is_set():
                held.set()
                go.wait(LONG)
            if status == "running" and held.is_set():
                raise RuntimeError("the hook refused this running")
        desk.host.publish_status = hook
        _alone(desk.pm.running("owner"))
        desk.pm.running("owner").instance.health_reason = lambda: "x"
        desk.pm.tick()
        assert held.wait(LONG)
        desk.pm.disable("owner", operator="op")
        teller, got = desk.pm._tellers["owner"], []

        def enable():
            try:
                got.append(desk.pm.enable("owner", operator="op"))
            except Exception as exc:          # noqa: BLE001 - what the enable raised is the result
                got.append(exc)
        t = threading.Thread(target=enable)
        t.start()
        assert wait_for(lambda: any(type(i) is tuple and i[1] is not None
                                    for i in list(teller._waiting)), LONG)
        run = desk.pm.running("owner")
        _alone(run)
        for reason in ("a", "b", "c"):
            run.instance.health_reason = lambda r=reason: r
            desk.pm.tick()
        assert teller.coalesced == 2
        go.set()
        t.join(LONG)
        print(f"\nheard {heard}; enable got {got!r}")
        assert heard[:4] == ["degraded(x)", "stopped", "running", "degraded(c)"]
        assert len(got) == 1 and isinstance(got[0], RuntimeError) \
            and "refused this running" in str(got[0])
    finally:
        go.set()
        desk.close()


# ---- verb names: a verb name may hold one dot ------------------------------------------------------ #
ACCEPTED = ["notify.send", "decision_file", "a", "a.b", "x-y_1.z-2_3",
            "x" * 32 + "." + "y" * 32]
REFUSED = ["a.b.c", ".send", "notify.", "notify..send", "Notify.send", "notify.Send",
           "notify.1send", "x" * 33 + ".y", "x." + "y" * 33, "notify .send", ""]


def _places(verb):
    """Whether each place that checks a verb name takes ``verb``."""
    def manifest_ok(source):
        m = valid_manifest()
        m["contract"] = "0.7"
        m["verbs"] = {"answers": [verb], "asks": [verb]}
        if source == "schema":
            import jsonschema
            return jsonschema.Draft202012Validator(schema("0.7")).is_valid(m)
        try:
            validate_manifest(m, host="composeio", section_validator=lambda s: [],
                              package=NO_PACKAGE)
            return True
        except ManifestRefused:
            return False

    def raises(fn):
        try:
            fn()
            return True
        except ValueError:
            return False

    class O(Owner):
        pass
    O.verb = verb
    return {
        "VERB_RE": VERB_RE.fullmatch(verb) is not None,
        "verb_of": verb_of(request_namespace(verb)) == verb,
        "manifest": manifest_ok("validator"),
        "schema": manifest_ok("schema"),
        "grant answer": grant_problem(f"verb.answer:{verb}", "composeio") is None,
        "grant ask": grant_problem(f"verb.ask:{verb}", "composeio") is None,
        "grant watch": grant_problem(f"verb.watch:{verb}", "composeio") is None,
        "host_verbs": raises(lambda: RequestHost(None, name="main", host_verbs=[verb])),
        "Owner.verb": raises(lambda: O()),
        "ask": ask_problem(verb, {}, 30.0, "r-1", None) is None,
    }


@pytest.mark.parametrize("verb", ACCEPTED)
def test_a_verb_name_with_one_dot_is_taken_in_every_place(verb):
    places = _places(verb)
    assert all(places.values()), places


@pytest.mark.parametrize("verb", REFUSED)
def test_a_verb_name_that_is_not_one_or_two_words_is_refused_in_every_place(verb):
    places = _places(verb)
    assert not any(places.values()), places


def test_the_verb_pattern_is_one_word_or_two_joined_by_one_dot():
    assert VERB == r"[a-z][a-z0-9_-]{0,31}(?:\.[a-z][a-z0-9_-]{0,31})?"


@pytest.mark.parametrize("level", ["subprocess", "inprocess"])
def test_notify_send_end_to_end(tmp_path, level):
    """A plug-in answers ``notify.send``: its consent grants ``verb.answer:notify.send``; a harness
    asks, and a plug-in that asks it (``verb.ask:notify.send``) too; each request goes on
    ``verbs/notify.send/request`` and is answered by the owner."""
    desk = Desk(tmp_path, level=level)
    try:
        desk.add("notify", {"answers": ["notify.send"]}, mode="answer", verb="notify.send")
        desk.add("sender", {"asks": ["notify.send"]})
        for domain, grant in (("notify", "verb.answer:notify.send"),
                              ("sender", "verb.ask:notify.send")):
            assert grant in desk.pm.consent.records(domain=domain)[-1].granted
        assert desk.pm._owner_of("notify.send")[1] is True
        desk.allowed.update({("harness:t", "notify.send"), ("plugin:sender", "notify.send")})
        got = desk.request("n-1", verb="notify.send", payload={"to": "op"}).result(LONG)
        assert (got.outcome, got.payload["rid"]) == ("answer", "n-1"), got
        tag = desk.do("sender", ask={"verb": "notify.send", "payload": {}, "within_s": 30})
        out = desk.outcome("sender", tag)
        assert out[2] == "answer", out
        on_bus = desk.collector.requests("notify.send")
        assert [m["verb"] for m in on_bus] == ["notify.send", "notify.send"]
        handled = desk.lines("notify", "handle")
        assert [h[6] for h in handled] == ["notify.send", "notify.send"]
        assert {h[2] for h in handled} == {"harness:t", "plugin:sender"}
        # the control: a plain one-word verb on the same host still works
        desk.add("plain", {"answers": ["plain_verb"]}, mode="answer", verb="plain_verb")
        desk.allowed.add(("harness:t", "plain_verb"))
        assert desk.request("p-1", verb="plain_verb").result(LONG).outcome == "answer"
    finally:
        desk.close()


def test_a_request_body_whose_verb_has_two_dots_is_bad_request(tmp_path):
    """Two dots in the body's verb: the request is ``bad-request``, its reason the one pattern."""
    from reqrep_helpers import Bench, asked
    b = Bench()
    try:
        b.owner("notify.send")
        b.allow(verb="notify.send")
        raw = b.raw()
        body = asked("r-1", "notify.send")
        body["verb"] = "notify.send.x"
        raw.publish(request_namespace("notify.send"), body)
        b.settle()
        assert wait_for(lambda: raw.got, LONG)
        assert raw.outcomes() == [("refusal", "bad-request")]
        body["request_id"], body["verb"] = "r-2", "notify.send"
        raw.publish(request_namespace("notify.send"), body)      # the control: one dot
        assert wait_for(lambda: len(raw.got) == 2, LONG)
        assert raw.outcomes()[1] == ("answer", None)
    finally:
        b.close()
