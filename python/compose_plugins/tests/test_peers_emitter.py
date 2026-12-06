"""The Emitter of ``compose_plugins.peers``: rounds, readings, the cut and the last frame
([PEER-R-SEND], [PEER-R-READING], [PEER-R-GOODBYE]), and its worker ([PEER-API] lifecycle)."""
from __future__ import annotations

import math
import threading
from datetime import datetime, timedelta, timezone

import pytest
from composebus.bus import ComposeIOBus

from peers_helpers import INSTANCE, T0, Station, ago, by_audience, peers, utc

A, B = "notice/agent-a/mail", "notice/agent-b/mail"


def reading(*items: dict, fragment: str = "mail"):
    """A function that makes the State inside ``snapshot``, so a refusal by ``Item`` itself
    counts as a snapshot that raised."""
    def make():
        api = peers()
        return api.State(tuple(api.Item(**{"since": ago(60), **one}) for one in items), fragment)
    return make


def empty():
    return peers().State()


def one(item_id: str = "m1", **more) -> dict:
    return {"id": item_id, **more}


def station(*audiences: str, **settings) -> Station:
    """A started station that has one item for each audience."""
    return Station({name: reading(one()) for name in audiences}, **settings).start()


def statuses(sent: list) -> dict:
    return {name: value["status"] for name, value in by_audience(sent).items()}


# --------------------------------------------------------------------------- #
# test_rounds
# --------------------------------------------------------------------------- #
def test_rounds_repeat_an_unchanged_state_each_period():
    it = station("agent-a", "agent-b")
    for seconds in (0, 30, 30, 30):
        sent = it.step(seconds)
        assert sorted(found.name for found in sent) == [A, B]
        assert it.count == 2
        assert {found.value["as_of"] for found in sent} == {utc(it.clock.wall)}
        assert {found.value["period_s"] for found in sent} == {30}
        assert [[i["id"] for i in found.value["items"]] for found in sent] == [["m1"], ["m1"]]


def test_rounds_are_not_sent_before_they_are_due():
    it = station("agent-a")
    assert len(it.step()) == 1
    assert it.step(29) == [] and it.count == 0
    assert len(it.step(1)) == 1


def test_rounds_ten_missed_periods_give_one():
    it = station("agent-a")
    it.step()
    assert len(it.step(305)) == 1
    assert [len(it.step(seconds)) for seconds in (0, 1, 1)] == [0, 0, 0]


def test_rounds_the_next_is_a_whole_period_after_a_late_one():
    it = station("agent-a")
    it.step()
    assert len(it.step(50)) == 1  # 20 s late; the old grid would be due again at 60
    assert it.step(10) == []
    assert it.step(19) == []
    assert len(it.step(1)) == 1


def test_rounds_declare_three_periods_before_the_first_frame_and_after_a_change():
    it = station("agent-a")
    first = it.step()[0]
    assert (first.staleness, first.hold, first.engine) == (90, False, "json")
    it.it.period_s = 10.0
    second = it.step(10)[0]
    assert (second.staleness, second.hold, second.value["period_s"]) == (30, False, 10)
    it.it.period_s = 60.0
    assert it.step(59) == []
    third = it.step(1)[0]
    assert (third.staleness, third.hold, third.value["period_s"]) == (180, False, 60)


def test_rounds_declare_the_name_of_a_later_audience_too():
    it = station("agent-a")
    it.step()
    it.pending["agent-b"] = empty
    sent = {found.name: found for found in it.step(30)}
    assert (sent[B].staleness, sent[B].hold) == (90, False)


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_rounds_follow_the_steady_clock(jump):
    it = station("agent-a")
    it.step()
    assert it.step(1, wall=jump) == []
    assert it.step(28) == []
    assert len(it.step(1)) == 1


def test_rounds_keep_one_instance_and_a_later_start_is_the_greater_text():
    it = station("agent-a")
    seen = {found.value["instance"] for _ in range(3) for found in it.step(30)}
    assert len(seen) == 1
    first = seen.pop()
    assert first.startswith(utc(T0 + timedelta(seconds=30)) + "-")
    other = station("agent-a")
    assert other.step(31)[0].value["instance"] > first > INSTANCE


# --------------------------------------------------------------------------- #
# test_unreadable
# --------------------------------------------------------------------------- #
def broken_source():
    raise OSError("the source is away")


BAD_ITEMS = {
    "id-empty": [one("")],
    "id-129": [one("x" * 129)],
    "id-control": [one("m\n1")],
    "id-number": [one(7)],
    "id-none": [one(None)],
    "id-twice": [one("m1"), one("m1", when="now")],
    "when-other": [one(when="soon")],
    "after-negative": [one(after_s=-1)],
    "after-nan": [one(after_s=math.nan)],
    "since-none": [one(since=None)],
    "one-bad-of-two": [one("m1"), one("")],
}


@pytest.mark.parametrize("first", ["agent-a", "agent-b"])
def test_unreadable_when_snapshot_raises(first):
    """The other audience has its frame, whichever is asked first, and the rounds go on."""
    it = station("agent-a", "agent-b")
    it.audiences = lambda: sorted(it.pending, key=lambda name: name != first)
    it.pending["agent-a"] = broken_source
    for seconds in (0, 30, 30):
        sent = it.step(seconds)
        assert statuses(sent) == {"agent-a": "unreadable", "agent-b": "ok"}
        assert len(by_audience(sent)["agent-b"]["items"]) == 1
    it.pending["agent-a"] = reading(one("m2"))
    assert statuses(it.step(30)) == {"agent-a": "ok", "agent-b": "ok"}


@pytest.mark.parametrize("label", sorted(BAD_ITEMS))
def test_unreadable_when_a_reading_breaks_the_frame(label):
    it = station("agent-a", "agent-b")
    it.pending["agent-a"] = reading(*BAD_ITEMS[label])
    assert statuses(it.step()) == {"agent-a": "unreadable", "agent-b": "ok"}
    assert statuses(it.step(30)) == {"agent-a": "unreadable", "agent-b": "ok"}


def test_unreadable_when_snapshot_gives_no_state():
    it = station("agent-a", "agent-b")
    it.pending["agent-a"] = lambda: None
    assert statuses(it.step()) == {"agent-a": "unreadable", "agent-b": "ok"}


def half_an_answer():
    yield "agent-a"
    raise OSError("the list broke off")


@pytest.mark.parametrize("fault", [broken_source, half_an_answer])
def test_unreadable_when_audiences_raises_goes_to_those_of_the_last_round(fault):
    it = station("agent-a", "agent-b")
    it.step()
    right, it.audiences = it.audiences, fault
    for _ in range(2):
        assert statuses(it.step(30)) == {"agent-a": "unreadable", "agent-b": "unreadable"}
    it.audiences = right
    assert statuses(it.step(30)) == {"agent-a": "ok", "agent-b": "ok"}


def test_unreadable_when_audiences_raises_at_first_goes_to_nobody():
    it = station("agent-a")
    right, it.audiences = it.audiences, broken_source
    assert statuses(it.step()) == {"nobody": "unreadable"}
    assert statuses(it.step(30)) == {"nobody": "unreadable"}
    it.audiences = right
    assert statuses(it.step(30))["agent-a"] == "ok"


@pytest.mark.parametrize("first", ["agent-a", "agent-b"])
def test_unreadable_an_exact_subscriber_that_raises_costs_nobody_else_a_frame(first, caplog):
    caplog.set_level("DEBUG")
    it = station("agent-a", "agent-b")
    it.audiences = lambda: sorted(it.pending, key=lambda name: name != first)

    def refuse(*_):
        raise RuntimeError("the subscriber is down")
    it.bus.subscribe(A, refuse)
    for seconds in (0, 30, 30):
        caplog.clear()
        assert statuses(it.step(seconds)) == {"agent-b": "ok"}  # the raise stops A's publish
        assert [r for r in caplog.records if not r.name.startswith("composebus")]


# --------------------------------------------------------------------------- #
# test_cut
# --------------------------------------------------------------------------- #
def sent_items(*items: dict) -> dict:
    """The one frame that a station sends for these items."""
    it = station("agent-a")
    it.pending["agent-a"] = reading(*items)
    return by_audience(it.step())["agent-a"]


def test_cut_to_20_keeps_the_count_of_25():
    made = sent_items(*(one(f"m{i:02d}", since=ago(1000 - i)) for i in range(25)))
    assert made["total"] == 25
    assert [found["id"] for found in made["items"]] == [f"m{i:02d}" for i in range(5, 25)]


def test_cut_takes_no_now_item_before_an_after_item():
    """The ``now`` items are the youngest and come last from the subclass."""
    olds = [one(f"a{i:02d}", since=ago(9000 - i)) for i in range(22)]
    rides = [one("r1", when="ride", since=ago(99999))]
    made = sent_items(*rides, *olds, *(one(f"n{i}", when="now", since=ago(i)) for i in range(3)))
    assert made["total"] == 26
    assert [found["id"] for found in made["items"]] == (
        ["n2", "n1", "n0"] + [f"a{i:02d}" for i in range(5, 22)])


def test_cut_orders_by_when_then_since_then_id():
    made = sent_items(one("r", when="ride", since=ago(900)), one("c", since=ago(50)),
                      one("b", since=ago(50)), one("d", since=ago(80)),
                      one("n", when="now", since=ago(1)))
    assert [found["id"] for found in made["items"]] == ["n", "d", "b", "c", "r"]
    assert made["total"] == 5


def test_cut_a_sent_frame_does_not_change_with_the_list_of_the_subclass():
    api, it = peers(), station("agent-a")
    pending = [api.Item(id="m1", since=ago(60))]
    it.pending["agent-a"] = lambda: api.State(pending, "mail")
    first = it.step()[0]
    pending.append(api.Item(id="m2", since=ago(50)))
    second = it.step(30)[0]
    pending.clear()
    third = it.step(30)[0]
    assert [found.value["total"] for found in (first, second, third)] == [1, 2, 0]
    for found in (first, second, third):
        assert found.live == found.value
    assert first.live is not second.live and first.live["items"] is not second.live["items"]


def test_cut_every_frame_is_a_new_object():
    it = station("agent-a", "agent-b")
    sent = it.step() + it.step(30)
    assert len({id(found.live) for found in sent}) == 4
    assert len({id(found.live["items"]) for found in sent}) == 4
    assert len({id(found.live["items"][0]) for found in sent}) == 4


def test_cut_makes_text_and_fragment_fit():
    it = station("agent-a")
    long_text, long_fragment = "t" * 61, "f" * 41
    it.pending["agent-a"] = reading(
        one("a", text=long_text), one("b", text="Disk\tfull\nnow\x00"), one("c", text="t" * 60),
        fragment=long_fragment)
    made = by_audience(it.step())["agent-a"]
    texts = [found["text"] for found in made["items"]]
    for short, whole in ((texts[0], long_text), (made["fragment"], long_fragment)):
        assert short[-1] == "…" and len(short) > 1 and whole.startswith(short[:-1])
    assert texts[1:] == ["Disk full now ", "t" * 60]


def test_cut_gives_an_after_item_the_age_of_its_emitter():
    made = sent_items(one("a", since=ago(4)), one("b", since=ago(3), after_s=0),
                      one("c", since=ago(2), after_s=60.5), one("n", when="now"),
                      one("r", when="ride"))
    assert {found["id"]: found.get("after_s") for found in made["items"]} == {
        "n": None, "a": 900, "b": 0, "c": 60.5, "r": None}


@pytest.mark.parametrize("validity", [None, 90.0])
def test_cut_validity_is_sent_only_when_it_is_set(validity):
    made = by_audience(station("agent-a", validity_s=validity).step())["agent-a"]
    assert made.get("validity_s") == validity and ("validity_s" in made) == (validity is not None)


# --------------------------------------------------------------------------- #
# test_goodbye, the Emitter's half (the Collector's is in test_peers_collector.py)
# --------------------------------------------------------------------------- #
def test_goodbye_stop_sends_stopping_to_each_audience_of_the_last_round():
    it = station("agent-a", "agent-b")
    instance = it.step()[0].value["instance"]
    it.clock.advance(7)
    sent = it.stop()
    assert statuses(sent) == {"agent-a": "stopping", "agent-b": "stopping"}
    assert {found.value["instance"] for found in sent} == {instance}
    assert {found.value["as_of"] for found in sent} == {utc(it.clock.wall)}


def test_goodbye_stop_without_a_time_uses_the_real_one():
    it = station("agent-a")
    it.step()
    before = utc(datetime.now(timezone.utc))
    it.it.stop()
    last = it.checked(1)
    after = utc(datetime.now(timezone.utc))
    assert statuses(last) == {"agent-a": "stopping"}
    assert before <= last[0].value["as_of"] <= after


def test_goodbye_without_audiences_nobody_gets_an_empty_ok_frame_each_round():
    it = station()
    for seconds in (0, 30, 30):
        made = by_audience(it.step(seconds))
        assert list(made) == ["nobody"]
        assert (made["nobody"]["status"], made["nobody"]["total"]) == ("ok", 0)
    assert statuses(it.stop()) == {"nobody": "stopping"}


def test_goodbye_an_audience_with_nothing_pending_gets_its_empty_frame():
    it = station("agent-a")
    it.step()
    it.pending["agent-a"] = empty
    made = by_audience(it.step(30))["agent-a"]
    assert (made["status"], made["total"], made["items"]) == ("ok", 0, [])


def test_goodbye_an_audience_that_left_gets_no_more_frames():
    it = station("agent-a", "agent-b")
    it.step()
    del it.pending["agent-a"]
    assert statuses(it.step(30)) == {"agent-b": "ok"}
    right, it.audiences = it.audiences, broken_source
    assert statuses(it.step(30)) == {"agent-b": "unreadable"}
    it.audiences = right
    assert statuses(it.stop()) == {"agent-b": "stopping"}


# --------------------------------------------------------------------------- #
# The settings and the worker ([PEER-API] refusals and lifecycle)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name,value", [
    ("name", "Mail"), ("name", ""), ("kind", "a/b"), ("kind", "k" * 33), ("period_s", 0),
    ("period_s", -1), ("period_s", math.nan), ("period_s", math.inf), ("period_s", True),
    ("after_s", -1), ("after_s", math.nan), ("validity_s", 89)])
def test_settings_a_wrong_one_is_refused_with_its_name_and_value(name, value):
    with pytest.raises(ValueError) as refused:
        Station({}, **{name: value})
    assert name in str(refused.value) and str(value) in str(refused.value)


def test_start_stop_without_a_worker_starts_no_thread():
    before = set(threading.enumerate())
    it = station("agent-a")
    it.step()
    assert set(threading.enumerate()) <= before
    it.stop()


class Waiter:
    """A bus whose notices set an event, per status and per round."""

    def __init__(self):
        self.bus, self.seen, self.second = ComposeIOBus(), {}, threading.Event()
        self.seen = {name: threading.Event() for name in ("ok", "stopping")}
        self.bus.on_message(self.hear)

    def hear(self, message):
        seen = self.seen[message.value["status"]]
        if seen.is_set():
            self.second.set()
        seen.set()


def test_start_stop_the_worker_sends_rounds_and_says_goodbye():
    api, waiter, before = peers(), Waiter(), set(threading.enumerate())

    class Source(api.Emitter):
        name = kind = "mail"
        period_s = 3600.0

        def audiences(self):
            return ["agent-a"]

        def snapshot(self, audience):
            return api.State()

    it = Source(waiter.bus)
    it.start()
    try:
        assert waiter.seen["ok"].wait(5)
        it.period_s = 0.2  # read by the next step, which comes at least once a second
        assert waiter.second.wait(5)
    finally:
        it.stop()
    assert waiter.seen["stopping"].is_set()
    assert set(threading.enumerate()) <= before


def test_start_stop_does_not_wait_for_a_hanging_source():
    api, waiter = peers(), Waiter()
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()

    class Source(api.Emitter):
        name = kind = "mail"

        def audiences(self):
            return ["agent-a"]

        def snapshot(self, audience):
            entered.set()
            release.wait(20)
            return api.State()

    it = Source(waiter.bus)
    it.start()
    try:
        assert entered.wait(5)
        threading.Thread(target=lambda: (it.stop(), stopped.set()), daemon=True).start()
        assert stopped.wait(6)  # the limit is 2 s; the rest is room for a loaded machine
    finally:
        release.set()
