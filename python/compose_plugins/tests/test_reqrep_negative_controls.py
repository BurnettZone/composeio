"""Negative controls of request and reply ([SPEC:REQREP-REQUEST-REPLY]): for every refusal, the very
check that its test runs is run again with a PLANTED FAULT that removes the refusal, and must go
red. A check that stays green with its refusal gone checks nothing (CXC-VISION-EPISTEMICS: an
instrument that can only report success is not an instrument).

Each control plants one fault with ``monkeypatch`` (undone after it) and expects the check to
fail: an AssertionError, or a TimeoutError of an outcome that never comes.
"""
from __future__ import annotations

import threading
from concurrent.futures import TimeoutError as FutureTimeout

import pytest

import reqrep_helpers
import test_reqrep_children as children
import test_reqrep_core as core
import test_reqrep_manifest as manifests
from compose_plugins import manifest as manifest_module
from compose_plugins import reqhost, requests, runner
from compose_plugins.lifecycle import PluginManager
from reqrep_helpers import Bench, Desk, TOwner

#: what a red check raises: a failed assert (or a pytest.raises that saw nothing), an outcome
#: that never came, or a field of an expected message that is not there
RED = (AssertionError, FutureTimeout, TimeoutError, KeyError, pytest.fail.Exception)


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    """A control waits seconds, not a minute, for an outcome its fault keeps from coming."""
    for module in (core, children, reqrep_helpers, manifests):
        monkeypatch.setattr(module, "LONG", 8.0)


def red(check, *args) -> None:
    with pytest.raises(RED):
        check(*args)


@pytest.fixture
def bench():
    made = []

    def make(**kw) -> Bench:
        made.append(Bench(**kw))
        return made[-1]
    yield make
    for one in made:
        for owner in []:
            owner.release.set()
        one.close()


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


# ---- refusals of the host, in its check order ------------------------------------ #
def test_nc_step_0_no_reply(bench, monkeypatch):
    monkeypatch.setattr(reqhost, "request_id_ok", lambda value: True)
    red(core.check_step_0, bench())


def test_nc_unstamped(bench, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_stamp_reason", lambda self, ask: None)
    red(core.check_forged_stamp_unstamped, bench())


def test_nc_stamp_before_bounds(bench, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_stamp_reason", lambda self, ask: None)
    red(core.check_stamp_before_bounds, bench())


def test_nc_strict_stamp_and_bridge(bench, monkeypatch):
    def by_length_only(stamp):
        return None if isinstance(stamp, str) and 0 < len(stamp) <= 256 else "no"
    monkeypatch.setattr(reqhost, "stamp_problem", by_length_only)
    monkeypatch.setattr(requests, "stamp_problem", by_length_only)
    red(core.check_stamp_id_alphabet, bench())


def test_nc_bad_request(bench, monkeypatch):
    monkeypatch.setattr(reqhost, "field_problem", lambda body, verb, now: None)
    red(core.check_field_bounds, bench())


def test_nc_duplicate_pending_id(bench, monkeypatch):
    # the one duplicate check, which step 1 asks and decide asks again after may_ask
    monkeypatch.setattr(reqhost.RequestHost, "_duplicate_reason", lambda self, ask: None)
    red(core.check_duplicate_pending, bench())


def test_nc_not_allowed(bench, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_grant_reason", lambda self, ask: None)
    red(core.check_unconsented_peer, bench())


def test_nc_not_allowed_child(desk, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_grant_reason", lambda self, ask: None)
    red(children.check_unconsented_child, desk())


def test_nc_may_ask_is_and(bench, monkeypatch):
    def either(self, stamped_by, verb, verified):
        hooks = [h for h in (self._hooks[2], self._hooks[3]) if h is not None]
        return any(h(stamped_by, verb, verified) is True for h in hooks)
    monkeypatch.setattr(reqhost.RequestHost, "may_ask", either)
    red(core.check_may_ask, bench().host)


def test_nc_unknown_verb_in_order(bench, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_owner_reason", lambda self, ask: None)
    red(core.check_order_no_owner, bench())


def test_nc_down(monkeypatch):
    monkeypatch.setattr(core.Toggle, "_owner_of", reqhost.RequestHost._owner_of)
    red(core.test_check_order_with_owner)


def test_nc_busy(bench, monkeypatch):
    real = reqhost.RequestHost._load_reason
    monkeypatch.setattr(reqhost.RequestHost, "_load_reason",
                        lambda self, ask: (real(self, ask), None)[1])
    red(core.check_busy_by_count, bench())


# ---- the guard on reply namespaces, and the matching of answers --------------------------- #
def test_nc_watcher_may_not_answer(bench, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_may_answer", staticmethod(lambda peer: True))
    monkeypatch.setattr(reqhost.RequestHost, "_is_owner", staticmethod(lambda pend, peer: True))
    red(core.check_watcher_cannot_answer, bench())


def test_nc_only_the_owner_answers_child(desk, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_may_answer", staticmethod(lambda peer: True))
    monkeypatch.setattr(reqhost.RequestHost, "_is_owner", staticmethod(lambda pend, peer: True))
    red(children.check_only_owner, desk())


def test_nc_reply_to_pin(bench, monkeypatch):
    def unpinned(self, namespace, body, size):
        if not isinstance(body, dict):
            return None
        return self._pending.get((body.get("to"), body.get("request_id")))
    monkeypatch.setattr(reqhost.RequestHost, "_match", unpinned)
    red(core.check_other_reply_namespace, bench())


def test_nc_one_ending_only(bench, monkeypatch):
    real = reqhost.RequestHost._end

    def keeps_the_entry(self, pend, outcome, stamp=None):
        real(self, pend, outcome, stamp)
        self._pending[pend.key] = pend                   # a mark of an ended request
    monkeypatch.setattr(reqhost.RequestHost, "_end", keeps_the_entry)
    red(core.check_one_ending_only, bench())


def test_nc_oversize_owner_answer(bench, monkeypatch):
    monkeypatch.setattr(reqhost, "PAYLOAD_MAX", 10 ** 9)
    red(core.check_oversize_answer, bench())


# ---- the owner's library -------------------------------------------------------- #
def test_nc_owner_library_drops_unstamped(monkeypatch):
    monkeypatch.setattr(requests, "_stamp_fields_ok", lambda body: True)
    red(core.check_owner_library_drops_unstamped, TOwner())


def test_nc_asker_local_timeout(monkeypatch):
    """The plant: the asker's wait never gives up by itself; only this control's release ends it.
    The check runs here, in the test, with ``core.LONG`` shortened so that its own join gives up
    and its assert goes red inside ``pytest.raises``; then the plant is released and every thread
    the check started is joined, so none outlives the test."""
    release = threading.Event()

    def never_gives_up(self, rid, wait, give_up):
        while not wait.event.wait(0.02):
            if release.is_set():
                break
        return wait.outcome
    monkeypatch.setattr(requests.Asker, "_await", never_gives_up)
    monkeypatch.setattr(core, "LONG", 5.0)
    before = set(threading.enumerate())
    try:
        with pytest.raises(AssertionError):
            core.check_asker_local_timeout()
    finally:
        release.set()
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
    assert set(threading.enumerate()) <= before, "a thread of the check outlived the control"


# ---- deadlines, the pipe and the exit of an owner (children) ------------------------------ #
def test_nc_not_delivered_needs_no_byte(desk, monkeypatch):
    monkeypatch.setattr(runner._Writer, "cancel", lambda self, ticket: False)
    red(children.check_pipe_at_deadline, desk())


def test_nc_owner_exit_ends_at_once(desk, monkeypatch):
    monkeypatch.setattr(reqhost.RequestHost, "_owner_gone", lambda self, owner: None)
    red(children.check_owner_exit, desk())


def test_nc_request_lines_are_commands(desk, monkeypatch):
    def droppable(self, line, ticket=None, owed=False):
        if ticket is not None:
            ticket.state = "unwritten"
        self.put(None, line)
    monkeypatch.setattr(runner._Writer, "put_command", droppable)
    red(children.test_request_lines_are_never_replaced, desk)


# ---- the request name holds no value afterwards --------------------------------------- #
def test_nc_no_value_kept(bench, monkeypatch):
    def keeps(self, namespace):
        bus = self._the_bus()
        if bus is not None and namespace not in self._declared:
            bus.declare_command(namespace, scope=self.SCOPE)
            self._declared.add(namespace)
    monkeypatch.setattr(reqhost.RequestHost, "_declare", keeps)
    red(core.check_no_value_kept, bench())


def test_nc_a_later_subscriber_of_a_name_that_keeps_its_value(desk, monkeypatch):
    """The host declares its names as commands that keep their value: the check must go red at a
    later exact subscriber, which is called not at all for the last value again."""
    def keeps(self, namespace):
        bus = self._the_bus()
        if bus is not None and namespace not in self._declared:
            bus.declare_command(namespace, scope=self.SCOPE)
            self._declared.add(namespace)
    monkeypatch.setattr(reqhost.RequestHost, "_declare", keeps)
    d = desk()
    with pytest.raises(AssertionError, match="later exact subscriber of verbs/"):
        children.check_a_later_subscriber_is_given_none(d)
    assert d.bus.get_state(children.NS) is not None     # the name kept its value


# ---- the manifest and the one owner --------------------------------------------------- #
def test_nc_verbs_entries(monkeypatch):
    monkeypatch.setattr(manifest_module, "_validate_verbs", lambda verbs, refuse: None)
    red(manifests.check_verbs_entries)


def test_nc_verb_owner(desk, monkeypatch):
    monkeypatch.setattr(PluginManager, "_check_verbs", lambda self, m, reserve=False: None)
    red(manifests.check_verb_owner, desk(host_verbs=["hostverb"]))
