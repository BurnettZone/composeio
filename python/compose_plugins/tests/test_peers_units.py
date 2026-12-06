"""Unit tests of ``compose_plugins.peers``: what the acceptance tests (``test_peers_*.py``) leave
open. The line's edges, damaged stores, the choices that the docstrings state, and real threads.
"""
from __future__ import annotations

import doctest
import json
import queue
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from composebus.bus import ComposeIOBus
from peers_helpers import (
    INSTANCE, T0, Rig, Station, ago, by_audience, frame, ids, item, later, peers, record, told,
)

MAIL = "notice/agent-a/mail"


def until(right, limit_s: float = 10.0) -> bool:
    """Wait until *right* gives something true; False when *limit_s* passes first."""
    end = time.monotonic() + limit_s
    while not right():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def test_the_example_in_the_module_text_runs():
    result = doctest.testmod(peers())
    assert result.attempted > 5 and result.failed == 0


# --------------------------------------------------------------------------- #
# What a digest tells ([PEER-API], [PEER-R-TOLD])
# --------------------------------------------------------------------------- #
def test_tells_a_now_item_only_itself():
    rig = Rig()
    rig.send(item("n1"), item("a1", "after", ago(60)), item("r1", "ride"))
    rig.send(item("d1", "after", ago(60)), kind="dsd")
    rig.send(item("c1", "ride"), kind="ctx")
    [digest] = rig.step()
    assert digest.tells == {"mail": ("n1",)}
    assert set(ids(digest)) == {"mail", "dsd", "ctx"}  # shown, and not told


def test_tells_a_due_after_item_with_the_younger_ones_of_its_kind():
    rig = Rig()
    rig.send(item("a2", "after", ago(10)), item("a1", "after", ago(900)))
    rig.send(item("d1", "after", ago(60)), kind="dsd")
    assert [digest.tells for digest in rig.step()] == [{"mail": ("a1", "a2")}]


def test_tells_both_classes_and_each_kind_of_which_it_tells_something():
    rig = Rig()
    rig.send(item("n1"), item("a1", "after", ago(900)))
    rig.send(item("d1", "after", ago(900)), kind="dsd")
    assert [digest.tells for digest in rig.step()] == [{"mail": ("n1", "a1"), "dsd": ("d1",)}]


def test_tells_the_items_behind_a_summary():
    rig = Rig(summary_above={"mail": 3})
    rig.send(*(item(f"a{number}", "after", ago(900)) for number in range(4)), item("r1", "ride"))
    [digest] = rig.step()
    assert digest.parts[0].summary == "5 mail" and ids(digest) == {"mail": []}
    assert digest.tells == {"mail": ("a0", "a1", "a2", "a3")}


def test_tells_nothing_that_was_told_or_is_under_an_open_ticket():
    rig = Rig()
    rig.send(item("m1"))
    rig.tell()
    rig.send(item("m1"), item("m2"))
    assert [digest.tells for digest in rig.step()] == [{"mail": ("m2",)}]
    rig.send(item("m1"), item("m2"), item("m3"))
    assert [digest.tells for digest in rig.step()] == [{"mail": ("m3",)}]


def test_tells_after_failed_only_what_is_still_open():
    rig = Rig()
    rig.send(item("m1"), item("m2"))
    [digest] = rig.step()
    rig.it.failed(digest.ticket)
    rig.send(item("m2"))
    assert [again.tells for again in rig.step()] == [{"mail": ("m2",)}]
    assert digest.tells == {"mail": ("m1", "m2")}  # a digest doesn't change


def test_tells_can_not_be_changed():
    rig = Rig()
    rig.send(item("m1"))
    [digest] = rig.step()
    with pytest.raises(TypeError):
        digest.tells["mail"] = ()


# --------------------------------------------------------------------------- #
# The total of a Part ([PEER-API], [PEER-R-CURRENT])
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("above,left", [({}, 20), ({"mail": 3}, 0)])
def test_total_counts_beyond_the_cut_and_behind_a_summary(above, left):
    rig = Rig(summary_above=above)
    rig.send(*(item(f"a{number:02d}", "after", ago(900)) for number in range(20)), total=25)
    [digest] = rig.step()
    for part in (digest.parts[0], rig.part()):
        assert (part.total, len(part.items)) == (25, left)


def test_total_counts_also_what_a_digest_does_not_tell():
    rig = Rig()
    rig.send(item("n1"), item("a1", "after", ago(60)), item("r1", "ride"))
    [digest] = rig.step()
    assert ids(digest) == {"mail": ["n1", "r1"]} and digest.parts[0].total == 3


@pytest.mark.parametrize("status", [None, "unreadable", "stopping"])
def test_total_is_that_of_the_last_ok_frame(status):
    rig = Rig()
    rig.send(item("m1"), total=25)
    rig.step()
    if status:
        rig.send(status=status)
    rig.walk(100)
    assert rig.part().as_of is not None and rig.part().total == 25
    rig.send(item("m1"), total=7)
    rig.step()
    assert rig.part().total == 7


def test_total_of_a_part_made_without_one_is_0():
    assert peers().Part("mail", "mail", "", (), None, None).total == 0


# --------------------------------------------------------------------------- #
# The line's edges ([PEER-R-LINE])
# --------------------------------------------------------------------------- #
def view(*fragments, as_of=None):
    api = peers()
    return api.View("agent-a", tuple(
        api.Part(f"k{number}", "e", words, (), None, as_of)
        for number, words in enumerate(fragments)), {})


def test_line_of_nothing_is_empty():
    assert peers().format_line(view()) == ""
    assert peers().format_line(view("", "")) == ""


def test_line_a_part_without_words_is_not_counted_as_left_out():
    line = peers().format_line(view("a" * 20, "", "b" * 20, "", "c" * 20, ""), limit=60)
    assert line == "a" * 20 + ", " + "b" * 20 + ", +1"


def test_line_of_exactly_the_limit_is_whole():
    words = ("a" * 20, "b" * 20, "c" * 16)  # 56 and two commas with a space
    assert peers().format_line(view(*words), limit=60) == ", ".join(words)
    longer = (*words[:2], "c" * 17)
    assert peers().format_line(view(*longer), limit=60) == ", ".join(longer[:2]) + ", +1"


def test_line_the_count_of_many_parts_stays_within_the_limit():
    line = peers().format_line(view(*["x" * 20] * 150), limit=60)
    assert line == "x" * 20 + ", " + "x" * 20 + ", +148"


def test_line_the_shortest_limit_leaves_room_for_a_mark():
    line = peers().format_line(view("12 letters and more", as_of=T0), 60, timezone.utc)
    assert line == "12 le… (as of 18:40)" and len(line) == 20


def test_line_the_time_is_in_the_given_zone_or_the_computers():
    east = timezone(timedelta(hours=5, minutes=30))
    assert peers().format_line(view("2 mail", as_of=T0), tz=east) == "2 mail (as of 00:10)"
    assert peers().format_line(view("2 mail", as_of=T0)) == (
        f"2 mail (as of {T0.astimezone():%H:%M})")


# --------------------------------------------------------------------------- #
# Damaged stores ([PEER-R-TOLD], [PEER-R-WATCH])
# --------------------------------------------------------------------------- #
DAMAGED = {"empty": b"", "cut off": b'{"marks": {"notice/agent-a/ma', "not JSON": b"told: m1",
           "a list": b"[1, 2]", "a number": b"7", "null": b"null", "not UTF-8": b'{"a": "\xff"}'}


@pytest.mark.parametrize("label", DAMAGED)
def test_store_a_damaged_file_raises_on_load_and_costs_only_the_marks(label, tmp_path, caplog):
    path = tmp_path / "told.json"
    path.write_bytes(DAMAGED[label])
    store = peers().FileStore(path)
    with pytest.raises(ValueError):
        store.load()
    rig = Rig(store)
    assert "store can't be read" in caplog.text
    rig.send(item("m1"))
    assert told(rig.tell()) == [["m1"]]
    again = rig.restarted(peers().FileStore(path))  # the file is right again
    again.send(item("m1"))
    assert again.step() == []


def test_store_a_file_that_is_not_there_is_empty_and_no_error(tmp_path, caplog):
    assert peers().FileStore(str(tmp_path / "told.json")).load() == {}
    Rig(peers().FileStore(tmp_path / "told.json"))
    assert caplog.text == ""


def test_store_a_save_that_fails_leaves_the_old_file(tmp_path):
    path = tmp_path / "told.json"
    store = peers().FileStore(path)
    store.save({"a": 1})
    with pytest.raises(TypeError):
        store.save({"a": 2, "b": object()})
    assert store.load() == {"a": 1}
    store.save({"a": 3})
    assert json.loads(path.read_text()) == {"a": 3}


def test_store_the_memory_store_gives_a_copy():
    store, data = peers().MemoryStore(), {"a": [1]}
    store.save(data)
    data["a"].append(2)
    store.load()["a"].append(3)
    assert store.load() == {"a": [1]}


RIGHT = {"day": "2026-12-06", "told": {"m1": "now"}}


@pytest.mark.parametrize("marks", [
    [], "x", 7, None, {MAIL: None}, {MAIL: []}, {MAIL: {}}, {MAIL: {"told": {"m1": "now"}}},
    {MAIL: {"day": "2026-12-06"}}, {MAIL: {**RIGHT, "day": 7}}, {MAIL: {**RIGHT, "day": "today"}},
    {MAIL: {**RIGHT, "told": ["m1"]}}, {MAIL: {**RIGHT, "told": {"m1": "soon"}}},
    {MAIL: {**RIGHT, "told": {"m1": ["now"]}}}], ids=repr)
def test_store_marks_of_a_wrong_type_are_none_and_stop_nothing(marks):
    store = peers().MemoryStore()
    other = {"notice/agent-a/dsd": {"day": "2026-12-06", "told": {"d1": "now"}}}
    store.save({"marks": {**marks, **other} if isinstance(marks, dict) else marks})
    rig = Rig(store)
    rig.send(item("m1"))
    rig.send(item("d1"), kind="dsd")
    whole = {"mail": ("m1",)} if isinstance(marks, dict) else {"mail": ("m1",), "dsd": ("d1",)}
    assert [digest.tells for digest in rig.tell()] == [whole]  # the right entry still counts


def test_store_not_writable_is_tried_again_at_each_step_and_logged_once(tmp_path, caplog):
    folder = tmp_path / "later"
    store = peers().FileStore(folder / "told.json")
    rig = Rig(store)
    rig.send(item("m1"))
    [digest] = rig.step()
    assert rig.it.confirmed(digest.ticket) is True
    for _ in range(5):
        rig.send(item("m1"))
        assert rig.step() == []
    assert caplog.text.count("store can't be written") == 1
    folder.mkdir()
    rig.step()
    again = rig.restarted()
    again.send(item("m1"))
    assert again.step() == []


def test_store_is_written_only_when_something_changed():
    class Counting(peers().MemoryStore):
        saves = 0

        def save(self, data):
            self.saves += 1
            super().save(data)

    rig = Rig(Counting())
    rig.send(item("m1"))
    rig.tell()
    before = rig.store.saves
    rig.walk(50, lambda: rig.send(item("m1")))
    assert rig.store.saves == before > 0


GOOD_OUTAGE = {"episode": 1796582400, "open": True}


@pytest.mark.parametrize("outages", [
    [], None, 7, {"mail": None}, {"mail": 5}, {"mail": {}}, {"mail": {"open": True}},
    {"mail": {**GOOD_OUTAGE, "episode": "1"}}, {"mail": {**GOOD_OUTAGE, "episode": True}},
    {"mail": {**GOOD_OUTAGE, "episode": 1.5}}, {"mail": {**GOOD_OUTAGE, "episode": 10 ** 30}},
    {"mail": {**GOOD_OUTAGE, "open": 1}}], ids=repr)
def test_store_a_damaged_outage_is_none_and_the_next_one_is_found(outages):
    store = peers().MemoryStore()
    store.save({"outages": outages})
    rig = Rig(store, base="Watchdog", expects=("mail",), tell=("operator",), first_frame_s=5)
    verdicts = [one.value for one in rig.heard if one.name == "watch/mail"]
    assert [(one["outage"], one["episode"]) for one in verdicts] == [(False, 0)]
    rig.walk(8)
    last = [one.value for one in rig.heard if one.name == "watch/mail"][-1]
    assert last["outage"] is True and last["episode"] == int(later(5).timestamp())


def test_store_a_good_outage_is_read_back():
    """The control of the test above: the same shape, undamaged, isn't dropped."""
    store = peers().MemoryStore()
    store.save({"outages": {"mail": GOOD_OUTAGE}})
    rig = Rig(store, base="Watchdog", expects=("mail",))
    [verdict] = [one.value for one in rig.heard if one.name == "watch/mail"]
    assert (verdict["outage"], verdict["episode"]) == (True, GOOD_OUTAGE["episode"])


def test_store_that_can_not_save_does_not_keep_an_outage_back():
    class Full(peers().MemoryStore):
        def save(self, data):
            raise OSError("the disk is full")

    rig = Rig(Full(), base="Watchdog", expects=("mail",), tell=("operator",), first_frame_s=5)
    rig.walk(9)
    last = {one.name: one.value for one in rig.heard}
    assert last["watch/mail"]["outage"] is True
    assert last["notice/operator/watch"]["fragment"] == "mail offline"


# --------------------------------------------------------------------------- #
# The Emitter's choices
# --------------------------------------------------------------------------- #
def mails(count: int = 1):
    api = peers()
    return api.State(tuple(api.Item(f"m{number}", T0) for number in range(count)), f"{count} mail")


def test_audiences_a_wrong_name_is_left_out_and_logged(caplog):
    station = Station({}).start()
    station.pending = {"agent-a": mails(), "agent b": mails(), "nobody": mails(), 7: mails()}
    assert list(by_audience(station.step())) == ["agent-a"]
    assert "agent b" in caplog.text


def test_audiences_twice_the_same_gets_one_frame():
    station = Station({"agent-a": mails()}).start()
    station.audiences = lambda: ["agent-a", "agent-a"]
    assert list(by_audience(station.step())) == ["agent-a"]


@pytest.mark.parametrize("found", [["agent b"], "agent-a", None, 7])
def test_audiences_without_one_right_name_can_not_be_read(found):
    station = Station({"agent-a": mails()}).start()
    station.step()
    station.audiences = lambda: found
    assert {name: value["status"] for name, value in by_audience(station.step(30)).items()} == {
        "agent-a": "unreadable"}


def test_stop_before_the_first_step_sends_nothing():
    assert Station({"agent-a": mails()}).start().stop() == []


def test_stop_twice_says_goodbye_once():
    station = Station({"agent-a": mails()}).start()
    station.step()
    assert [one.value["status"] for one in station.stop()] == ["stopping"]
    assert station.stop() == [] and station.step(60) == [] and station.count == 0


def test_start_again_after_stop_is_a_new_instance_with_a_round_at_once():
    station = Station({"agent-a": mails()}).start()
    first = station.step()[0].value["instance"]
    with pytest.raises(RuntimeError):
        station.it.start(worker=False)
    station.stop()
    station.it.start(worker=False)
    assert station.step(1)[0].value["instance"] > first


def test_validity_grows_with_the_period():
    station = Station({"agent-a": mails()}, validity_s=100).start()
    assert station.step()[0].value["validity_s"] == 100
    station.it.period_s = 50
    assert station.step(60)[0].value["validity_s"] == 150


@pytest.mark.parametrize("period", [0, -1, None, "30", True, float("nan")])
def test_a_wrong_period_while_it_runs_raises_in_step(period):
    station = Station({"agent-a": mails()}).start()
    station.step()
    station.it.period_s = period
    with pytest.raises(ValueError, match="period_s"):
        station.it.step(9999.0, later(9999))


@pytest.mark.parametrize("bad", [
    lambda api: api.Item("m1", datetime(2026, 12, 6)), lambda api: api.Item("m1", T0, "now", 5.0),
    lambda api: api.Item("m1", T0, "after", -1.0), lambda api: api.Item("m1", T0, text=None),
    lambda api: api.Item("x" * 129, T0)])
def test_an_item_that_breaks_the_frame_also_behind_the_cut(bad):
    api = peers()
    good = tuple(api.Item(f"g{number:02d}", ago(99), "now") for number in range(20))
    station = Station({"agent-a": api.State(good + (bad(api),), "21 mail")}).start()
    assert station.step()[0].value["status"] == "unreadable"


def test_the_cut_takes_ride_items_first_and_the_oldest_of_a_sort():
    api = peers()
    items = [api.Item(f"{when[0]}{age:02d}", ago(age), when)
             for when in ("ride", "after", "now") for age in range(9)]
    made = Station({"agent-a": api.State(items, "27")}).start().step()[0].value
    assert [one["id"] for one in made["items"]] == [
        *(f"n{age:02d}" for age in range(8, -1, -1)), *(f"a{age:02d}" for age in range(8, -1, -1)),
        "r01", "r00"]
    assert made["total"] == 27


@pytest.mark.parametrize("when", ["now", "ride"])
def test_the_cut_inside_one_sort_keeps_the_newest_20(when):
    api = peers()
    items = [api.Item(f"m{age:02d}", ago(age), when) for age in range(25)]
    made = Station({"agent-a": api.State(items, "25")}).start().step()[0].value
    assert [one["id"] for one in made["items"]] == [f"m{age:02d}" for age in range(19, -1, -1)]


def test_the_cut_among_items_of_one_time_does_not_depend_on_their_order():
    api = peers()
    items = [api.Item(f"m{number:02d}", T0, "now") for number in range(25)]
    kept = [[one["id"] for one in Station({"agent-a": api.State(tuple(order), "25")}).start()
             .step()[0].value["items"]] for order in (items, items[::-1])]
    assert kept[0] == kept[1] and len(kept[0]) == 20


def test_a_new_item_is_told_while_more_than_20_older_ones_are_open():
    """From an Emitter to a Collector: each of 30 items is told once, as it comes."""
    api, rig, open_items = peers(), Rig(), []
    it = source(rig.bus, period_s=1, snapshot=lambda self, audience: api.State(
        tuple(open_items), f"{len(open_items)} mail"))
    it.start(worker=False)
    for number in range(30):
        open_items.append(api.Item(f"m{number:02d}", rig.clock.wall, "now"))
        it.step(rig.clock.steady, rig.clock.wall)
        assert [digest.tells for digest in rig.tell()] == [{"mail": (f"m{number:02d}",)}]
    assert rig.part().total == 30


@pytest.mark.parametrize("item_id", ["", "x" * 129, "a\nb", 7, None], ids=repr)
def test_the_emitter_itself_checks_an_item_that_was_made_with_a_wrong_id(item_id):
    api = peers()
    wrong = api.Item(item_id, T0)  # made here, so it isn't the item that refuses
    station = Station({"agent-a": api.State((wrong,), "1"), "agent-b": mails()}).start()
    made = by_audience(station.step())
    assert {name: one["status"] for name, one in made.items()} == {
        "agent-a": "unreadable", "agent-b": "ok"}


def test_the_time_of_an_item_is_sent_as_utc():
    api = peers()
    east = timezone(timedelta(hours=2))
    state = api.State((api.Item("m1", T0.astimezone(east) + timedelta(microseconds=1999)),), "1")
    station = Station({"agent-a": state}).start()
    assert station.step()[0].value["items"][0]["since"] == "2026-12-06T18:40:00.001Z"


def test_a_name_that_could_not_be_declared_is_declared_at_the_next_round():
    station = Station({"agent-a": mails()}).start()
    declare, station.bus.register_namespace = station.bus.register_namespace, None
    assert station.step() == [] and station.count == 0
    station.bus.register_namespace = declare
    [sent] = station.step(30)
    assert sent.staleness == 90 and station.count == 1


# --------------------------------------------------------------------------- #
# The Collector's and the Watchdog's choices
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("field", ["period_s", "validity_s"])
def test_a_number_too_large_for_a_float_is_a_bad_frame(field):
    rig = Rig()
    rig.send(item("m1"), **{field: 10 ** 400})
    assert rig.step() == [] and rig.count("bad-frame") == 1


@pytest.mark.parametrize("refused,reason", [
    ({"total": -1}, "bad-frame"), ({"v": 2}, "newer-version"),
    ({"instance": INSTANCE.replace("17:03", "16:03")}, "older-instance")])
def test_a_refused_frame_is_not_heard(refused, reason):
    """It postpones no silence, and leaves ``since`` and the mark of age alone."""
    rig = Rig()
    rig.send(item("m1"), period_s=10)
    rig.step()
    before = rig.it.view("agent-a").conditions["mail"]
    rig.walk(29, lambda: rig.send(item("m2"), **{"period_s": 10, **refused}))
    assert rig.it.view("agent-a").conditions["mail"] == before and before.state == "live"
    rig.step()
    found = rig.it.view("agent-a")
    assert (found.conditions["mail"].state, found.conditions["mail"].since) == (
        "silent", rig.clock.wall)
    assert rig.held() == {"mail": ["m1"]} and rig.part().as_of is not None
    assert (rig.count("accepted"), rig.count(reason)) == (1, 29)


def test_of_two_frames_of_one_name_between_steps_the_newest_is_held_and_one_counts():
    rig = Rig()
    rig.send(item("m1"))
    rig.send(item("m2"))
    assert told(rig.step()) == [["m2"]]
    assert rig.held() == {"mail": ["m2"]} and rig.count("accepted") == 1


def test_two_instances_between_steps_are_both_taken_in_and_the_later_start_counts():
    rig = Rig()
    rig.send(item("m2"), instance=INSTANCE.replace("17:03", "18:03"))
    rig.send(item("m1"))
    rig.step()
    assert rig.held() == {"mail": ["m2"]}
    assert (rig.count("accepted"), rig.count("older-instance")) == (1, 1)


@pytest.mark.parametrize("gap,state", [(5, "silent"), (6, "live")])
def test_away_is_a_gap_above_five_ticks(gap, state):
    rig = Rig()
    rig.send(item("m1"), period_s=1)
    rig.step()
    rig.step(gap)
    assert rig.state() == state
    rig.step(1)  # one period later it is judged again
    assert rig.state() == "silent"


def test_an_unlisted_event_counts_as_not_listed():
    rig = Rig()
    rig.bus.publish_event("other/name", {"a": 1})
    assert (rig.count("not-listed"), rig.count("not-state")) == (1, 0)
    rig.bus.publish_event(MAIL, {"a": 1})
    assert (rig.count("not-listed"), rig.count("not-state")) == (1, 1)


def test_confirmed_is_true_when_save_raises_and_the_next_step_saves():
    class Broken(peers().MemoryStore):
        broken = False

        def save(self, data):
            if self.broken:
                raise OSError("the disk is full")
            super().save(data)

    rig = Rig(Broken())
    rig.send(item("m1"))
    [digest] = rig.step()
    rig.store.broken = True
    assert rig.it.confirmed(digest.ticket) is True
    assert not rig.store.load().get("marks")
    rig.store.broken = False
    rig.step()
    assert rig.store.load()["marks"][MAIL]["told"] == {"m1": "now"}


def test_the_ticket_is_open_in_deliver_and_closed_after_false():
    rig, answers = Rig(), []
    rig.answer = lambda digest: answers.append(
        (rig.it.held(digest.ticket), rig.it.failed(digest.ticket))) or True
    rig.send(item("m1"))
    [first] = rig.step()
    rig.answer = lambda digest: False
    [second] = rig.step()  # failed in deliver, so it comes again at once
    assert answers == [(True, True)] and second.tells == first.tells
    assert rig.it.confirmed(second.ticket) is False


def test_a_watchdog_gives_verdicts_only_for_those_it_expects():
    rig = Rig(base="Watchdog", expects=("mail",))
    rig.walk(9, lambda: (rig.send(), rig.send(kind="dsd")))
    assert {one.name for one in rig.heard if one.name.startswith("watch/")} == {"watch/mail"}
    assert rig.state("dsd") == "live"  # the control: it was heard


@pytest.mark.parametrize("answer", [None, 1, "yes"])
def test_an_answer_of_deliver_that_is_no_bool_waits_as_after_a_raise(answer, caplog):
    rig = Rig(ticket_s=10)
    rig.answer = lambda digest: answer
    rig.send(item("m1"))
    assert len(rig.step()) == 1
    assert "not True or False" in caplog.text
    rig.send(item("m1"), item("m2"))
    assert [digest.tells for digest in rig.step()] == [{"mail": ("m2",)}]  # a new one doesn't wait
    assert rig.walk(8) == [] and told(rig.walk(1)) == [["m1"]]


def test_an_item_that_closed_under_an_open_ticket_can_come_again():
    rig = Rig()
    rig.send(item("m1"), item("m2"))
    [digest] = rig.step()
    rig.send(item("m2"))
    assert rig.step() == []
    rig.send(item("m1"), item("m2"))
    assert [again.tells for again in rig.step()] == [{"mail": ("m1",)}]
    assert rig.it.confirmed(digest.ticket)


def test_stop_closes_the_open_tickets_and_the_next_start_tells_again():
    rig = Rig()
    rig.send(item("m1"))
    [digest] = rig.step()
    rig.it.stop()
    answers = [rig.it.confirmed, rig.it.held, rig.it.failed]
    assert [answer(digest.ticket) for answer in answers] == [False] * 3
    rig.it.start(worker=False)
    with pytest.raises(RuntimeError):
        rig.it.start(worker=False)
    assert rig.it.confirmed(digest.ticket) is False and rig.held() == {}
    rig.send(item("m1"))
    assert told(rig.step()) == [["m1"]] and rig.count("accepted") == 1


def test_after_stop_nothing_is_heard_and_no_step_offers():
    rig = Rig()
    rig.it.stop()
    rig.send(item("m1"))
    assert rig.step() == [] and rig.it.step(9999.0, T0) == 0 and rig.count("accepted") == 0


def test_stop_in_deliver_ends_the_step():
    rig = Rig()
    rig.answer = lambda digest: rig.it.stop() or True
    rig.send(item("m1"))
    rig.send(item("m1"), audience="agent-b")
    assert len(rig.step()) == 1


def test_stopped_and_unreadable_share_one_grace():
    rig = Rig(base="Watchdog", expects=("mail",), grace_s=10)

    def outage():
        return [one.value["outage"] for one in rig.heard if one.name == "watch/mail"][-1]

    rig.send(status="stopping")
    rig.walk(6)
    later_instance = INSTANCE.replace("17:03", "18:03")
    rig.walk(4, lambda: rig.send(status="unreadable", instance=later_instance))
    assert outage() is False
    rig.walk(4, lambda: rig.send(status="unreadable", instance=later_instance))
    assert outage() is True


@pytest.mark.parametrize("name,value", [
    ("grace_s", -1), ("grace_s", None), ("first_frame_s", float("inf")),
    ("first_frame_s", 10 ** 400), ("tell", "operator"), ("tell", ("nobody",)), ("tell", ("a b",)),
    ("period_s", 0), ("name", "Watch")])
def test_a_wrong_setting_of_the_watchdog_is_refused_with_its_name(name, value):
    kind = type("Mine", (peers().Watchdog,), {name: value})
    with pytest.raises(ValueError, match=name):
        kind(ComposeIOBus(), store=peers().MemoryStore())


# --------------------------------------------------------------------------- #
# Real threads, each test with a fixed limit
# --------------------------------------------------------------------------- #
def source(bus, *, period_s: float = 0.2, **methods):
    """An Emitter named ``mail`` with one ``now`` item for ``agent-a``."""
    api = peers()
    body = {"name": "mail", "kind": "mail", "period_s": period_s,
            "audiences": lambda self: ["agent-a"],
            "snapshot": lambda self, audience: api.State((api.Item("m1", T0, "now"),), "1 mail")}
    return type("Source", (api.Emitter,), {**body, **methods})(bus)


def test_threads_a_worker_goes_on_after_a_step_that_raised(caplog):
    bus = ComposeIOBus()
    sent, it = record(bus), source(bus)
    it.start()
    try:
        assert until(lambda: sent)
        it.period_s = 0  # wrong while it runs
        assert until(lambda: "a step failed" in caplog.text)
        it.period_s = 0.2
        before = len(sent)
        assert until(lambda: len(sent) > before + 1)
    finally:
        it.stop()


def test_threads_a_publish_that_hangs_holds_stop_up_for_two_seconds_at_most(caplog):
    bus, free, inside = ComposeIOBus(), threading.Event(), threading.Event()
    sent, it = record(bus), source(bus)
    it.start(worker=False)
    it.step(0.0, T0)
    bus.on_message(lambda message: (inside.set(), free.wait(20)))
    stepping = threading.Thread(target=it.step, args=(60.0, later(60)), daemon=True)
    stepping.start()
    try:
        assert inside.wait(5)
        began = time.monotonic()
        it.stop()
        assert time.monotonic() - began < 2.5 and "no goodbye" in caplog.text
    finally:
        free.set()
        stepping.join(5)
    assert [one.value["status"] for one in sent] == ["ok", "ok"]


@pytest.mark.parametrize("which", ["emitter", "collector"])
def test_threads_stop_ends_within_two_seconds_though_the_subclass_hangs(which):
    bus, free, inside = ComposeIOBus(), threading.Event(), threading.Event()

    def hang(self, _):
        inside.set()
        free.wait(20)
        return False

    if which == "emitter":
        it = source(bus, snapshot=hang)
    else:
        kind = type("Slow", (peers().Collector,), {"accepts": ("notice/*",), "deliver": hang})
        it = kind(bus, store=peers().MemoryStore())
    it.start()
    bus.publish_state(MAIL, frame(item("m1")))
    try:
        assert inside.wait(5)
        began = time.monotonic()
        it.stop()
        assert time.monotonic() - began < 2.5
    finally:
        free.set()


def test_threads_a_worker_steps_at_least_once_a_second_with_the_real_clocks():
    api, bus, steps = peers(), ComposeIOBus(), []

    def step(self, steady, wall):
        steps.append((self, steady - time.monotonic(), wall - datetime.now(timezone.utc)))
        return 0

    emitter = source(bus, period_s=30.0, step=step)
    collector = type("Ticks", (api.Collector,), {"tick_s": 0.1, "step": step})(
        bus, store=api.MemoryStore())
    for one in (emitter, collector):
        one.start()
    try:
        time.sleep(3)
    finally:
        for one in (emitter, collector):
            one.stop()
    count = {one: sum(one is who for who, _, _ in steps) for one in (emitter, collector)}
    assert count[emitter] >= 2 and 8 <= count[collector] <= 31
    assert all(abs(steady) < 1 and abs(wall) < timedelta(seconds=1) for _, steady, wall in steps)


def test_threads_two_answers_at_once_are_saved_one_after_the_other():
    class Slow(peers().MemoryStore):
        inside, most = 0, 0

        def save(self, data):
            self.inside += 1
            self.most = max(self.most, self.inside)
            time.sleep(0.1)
            super().save(data)
            self.inside -= 1

    rig = Rig(Slow())
    for number in range(4):
        rig.send(item("m1"), audience=f"agent-{number}")
    threads = [threading.Thread(target=rig.it.confirmed, args=(digest.ticket,), daemon=True)
               for digest in rig.step()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert (len(threads), rig.store.most) == (4, 1)
    assert len(rig.store.load()["marks"]) == 4


def test_threads_a_reading_that_ends_after_stop_is_not_sent():
    bus, free, inside = ComposeIOBus(), threading.Event(), threading.Event()
    sent = record(bus)

    def snapshot(self, audience):
        inside.set()
        free.wait(20)
        return mails()

    it = source(bus, snapshot=snapshot)
    stepping = threading.Thread(target=it.step, args=(0.0, T0), daemon=True)
    it.start(worker=False)
    stepping.start()
    assert inside.wait(5)
    it.stop(T0)
    free.set()
    stepping.join(5)
    assert not stepping.is_alive()
    assert [one.value["status"] for one in sent] == ["stopping"]


class Crowd:
    """Threads that publish to, confirm at and look into one Collector until ``over`` is set."""

    audiences = ("agent-a", "agent-b", "agent-c")

    def __init__(self):
        api, crowd = peers(), self
        self.bus, self.over, self.tickets = ComposeIOBus(), threading.Event(), queue.Queue()
        self.faults, self.confirmed = [], []

        class Busy(api.Collector):
            accepts, tick_s, ticket_s = ("notice/*",), 0.01, 30.0

            def deliver(self, digest):
                crowd.tickets.put(digest)
                return True

        self.it = Busy(self.bus, store=api.MemoryStore())

    def run(self, *work) -> list:
        """A thread for each ``(method, arguments...)``; what it raises goes to ``faults``."""
        def guarded(method, *args):
            try:
                method(*args)
            except BaseException as fault:  # it must reach the test
                self.faults.append(fault)

        threads = [threading.Thread(target=guarded, args=one, daemon=True) for one in work]
        for thread in threads:
            thread.start()
        return threads

    def publish(self, audience):
        """The newest 15 of ever more items, so that each closes after a while."""
        number = 0
        while not self.over.is_set():
            number += 1
            self.send(audience, *(f"m{one:06d}" for one in range(max(0, number - 15), number)))
            time.sleep(0.002)

    def send(self, audience, *names):
        self.bus.publish_state(f"notice/{audience}/mail", frame(
            *(item(name) for name in names), audience=audience))

    def answer(self):
        while not (self.over.is_set() and self.tickets.empty()):
            try:
                digest = self.tickets.get(timeout=0.05)
            except queue.Empty:
                continue
            self.it.held(digest.ticket)
            if self.it.confirmed(digest.ticket):
                self.confirmed.extend((digest.audience, one) for one in digest.tells["mail"])

    def look(self):
        while not self.over.is_set():
            for audience in self.audiences:
                assert all(len(part.items) <= 15 for part in self.it.view(audience).parts)
            assert min(self.it.counts().values()) >= 0


def test_threads_publish_confirm_view_and_stop_at_the_same_time():
    """Four seconds of everything at once, with restarts between. No call raises, no item is
    confirmed twice, and the frames that come last are told whatever happened before."""
    crowd = Crowd()
    crowd.it.start()
    threads = crowd.run(*((crowd.publish, name) for name in crowd.audiences),
                        (crowd.answer,), (crowd.answer,), (crowd.look,))
    end, restarts = time.monotonic() + 4, 0
    while time.monotonic() < end:
        time.sleep(0.2)
        crowd.it.stop()
        crowd.it.start()
        restarts += 1
    crowd.over.set()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    assert crowd.faults == [] and restarts >= 3

    for audience in crowd.audiences:
        crowd.send(audience, "last")
    assert until(lambda: 3 == sum("last" in one.tells["mail"] for one in list(crowd.tickets.queue)))
    for thread in crowd.run((crowd.answer,)):
        thread.join(10)
    crowd.it.stop()
    assert crowd.faults == []
    assert {(name, "last") for name in crowd.audiences} <= set(crowd.confirmed)
    assert len(crowd.confirmed) == len(set(crowd.confirmed)) > 100


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_threads_an_outage_from_begin_to_end():
    """An Emitter that dies without a goodbye, with a Collector and a Watchdog that hear it."""
    api, bus, digests, dead = peers(), ComposeIOBus(), [], threading.Event()
    sent = record(bus)

    def snapshot(self, audience):
        if dead.is_set():
            raise SystemExit  # ends its thread at once, and nothing else
        return api.State((api.Item("m1", T0, "now"),), "1 mail")

    class Agent(api.Collector):
        accepts, tick_s = ("notice/agent-a/*",), 0.05

        def deliver(self, digest):
            digests.append(digest)
            return self.confirmed(digest.ticket)

    class Guard(api.Watchdog):
        expects, tell, tick_s, period_s = ("mail",), ("agent-a",), 0.05, 0.1

    def verdict():
        return [one.value for one in sent if one.name == "watch/mail"][-1]

    first, second = (source(bus, period_s=0.5, **more) for more in ({"snapshot": snapshot}, {}))
    agent, guard = Agent(bus, store=api.MemoryStore()), Guard(bus, store=api.MemoryStore())
    try:
        for one in (agent, guard, first):
            one.start()
        assert until(lambda: digests) and digests[0].tells == {"mail": ("m1",)}
        assert until(lambda: verdict()["condition"] == "live")
        assert verdict()["outage"] is False

        dead.set()
        assert until(lambda: verdict()["outage"])
        assert verdict()["condition"] == "silent" and verdict()["episode"] > 0
        assert until(lambda: len(digests) == 2)
        outage = f"mail:{verdict()['episode']}"
        assert digests[1].tells == {"watch": (outage,)}
        mail = {part.kind: part for part in agent.view("agent-a").parts}["mail"]
        assert [one.id for one in mail.items] == ["m1"] and mail.as_of is not None

        second.start()
        assert until(lambda: not verdict()["outage"])
        assert until(lambda: ids(agent.view("agent-a")) == {"mail": ["m1"]})
        assert agent.view("agent-a").parts[0].as_of is None
        time.sleep(0.5)
        assert len(digests) == 2  # the kept item was told once, the outage once
    finally:
        for one in (second, guard, agent, first):
            one.stop()
    assert "stopping" in {one.value.get("status") for one in sent}
