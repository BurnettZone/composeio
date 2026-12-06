"""What a Collector of ``compose_plugins.peers`` tells, when, and how often
([PEER-R-RULES], [PEER-R-LINE], [PEER-R-TOLD], [PEER-R-CURRENT])."""
from __future__ import annotations

import copy
import json
from datetime import timedelta, timezone

import pytest

from peers_helpers import T0, Rig, ago, ids, item, later, peers, told

DAY = 86400


# --------------------------------------------------------------------------- #
# test_when
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("age", [0, 60, 900])
def test_when_an_after_item_comes_at_its_age(age):
    rig = Rig()
    rig.step(10)
    rig.send(item("m1", "after", ago(0), after_s=age + 100))
    rig.step()
    assert rig.at(later(age + 99)) == []
    assert told(rig.at(later(age + 100))) == [["m1"]]


def test_when_an_after_item_comes_at_its_age_second_by_second():
    """Without a jump of the wall clock, and with frames that repeat the item."""
    rig = Rig()

    def say():
        rig.send(item("m1", "after", T0, after_s=40))
    assert rig.walk(39, say) == []
    assert told(rig.walk(1, say)) == [["m1"]]


@pytest.mark.parametrize("since", [ago(5000), T0, later(5000)])
def test_when_a_now_item_comes_at_the_next_step(since):
    rig = Rig()
    rig.send(item("m1", since=since))
    assert told(rig.step()) == [["m1"]]


def test_when_a_ride_item_alone_gives_no_digest():
    rig = Rig()
    rig.send(item("r1", "ride", ago(9 * DAY)), kind="ctx")
    assert rig.walk(20) == []
    assert rig.at(later(DAY)) == []
    assert rig.held() == {"ctx": ["r1"]}


def test_when_a_ride_item_goes_along_each_time():
    rig = Rig()
    rig.send(item("r1", "ride"), kind="ctx")
    for name in ("m1", "m2"):
        rig.send(item(name))
        new = rig.tell()
        assert [ids(digest) for digest in new] == [{"mail": [name], "ctx": ["r1"]}]


def test_when_only_a_due_item_starts_a_turn():
    api = peers()
    starts = {when: api.Item(id="m1", since=T0, when=when).starts_turn
              for when in ("now", "after", "ride")}
    assert starts == {"now": True, "after": True, "ride": False}


# --------------------------------------------------------------------------- #
# test_line
# --------------------------------------------------------------------------- #
def view(*parts: tuple):
    """A View with a Part for each ``(fragment, as_of)``."""
    api = peers()
    made = tuple(api.Part(kind=f"k{i}", emitter=f"e{i}", fragment=fragment, items=(),
                          summary=None, as_of=as_of) for i, (fragment, as_of) in enumerate(parts))
    return api.View("agent-a", made, {})


def line(*parts: tuple, **settings) -> str:
    return peers().format_line(view(*parts), **{"tz": timezone.utc, **settings})


def test_line_joins_the_fragments_that_are_not_empty():
    assert line(("2 mail", None), ("", None), ("1 DSD", None), ("ctx 45%", None)) == (
        "2 mail, 1 DSD, ctx 45%")
    assert line() == ""


def test_line_marks_an_old_fragment_in_the_given_zone():
    parts = (("2 mail", T0), ("1 DSD", None))
    assert line(*parts) == "2 mail (as of 18:40), 1 DSD"
    assert line(*parts, tz=timezone(timedelta(hours=-5))) == "2 mail (as of 13:40), 1 DSD"


def test_line_of_six_long_fragments_stays_within_the_limit():
    fragments = [letter * 40 for letter in "abcdef"]
    assert line(*((one, None) for one in fragments)) == f"{fragments[0]}, {fragments[1]}, +4"


def test_line_counts_the_parts_left_out_within_the_limit():
    """Three fragments are 120 characters: they fit alone, and not with ``, +1`` behind."""
    three = [("a" * 40, None), ("b" * 38, None), ("c" * 38, None)]
    assert line(*three) == ", ".join(one for one, _ in three)
    assert line(*three, ("d", None)) == f"{'a' * 40}, {'b' * 38}, +2"


def test_line_stops_at_the_first_fragment_that_does_not_fit():
    long = [(letter * 40, None) for letter in "abc"]
    assert line(*long, ("ctx 5%", None)) == f"{'a' * 40}, {'b' * 40}, +2"


@pytest.mark.parametrize("limit,most", [(120, 40), (100, 33), (60, 20)])
def test_line_one_fragment_with_its_mark_takes_at_most_a_third(limit, most):
    for as_of, mark in ((None, ""), (T0, " (as of 18:40)")):
        words = "w" * 40
        found = line((words, as_of), limit=limit)
        if len(words + mark) <= most:
            assert found == words
            continue
        assert len(found) <= most and found.endswith("…" + mark)
        kept = found[:len(found) - len("…" + mark)]
        assert kept and words.startswith(kept)


def test_line_a_fragment_that_fits_with_its_mark_is_whole():
    assert line(("w" * 26, T0)) == "w" * 26 + " (as of 18:40)"


def test_line_refuses_a_limit_below_60():
    assert line(("2 mail", None), limit=60) == "2 mail"
    with pytest.raises(ValueError):
        line(("2 mail", None), limit=59)


def test_line_shows_each_kind_with_an_untold_item_and_no_told_one():
    """``disk`` is told; ``dsd`` isn't due and only shows its count; ``ctx`` goes along."""
    rig = Rig()
    rig.send(item("d1"), kind="disk", fragment="disk 91%")
    assert told(rig.tell()) == [["d1"]]
    rig.send(item("r1", "ride", ago(9000)), kind="ctx", fragment="ctx 45%")
    rig.send(item("s1", "after", ago(60)), kind="dsd", fragment="1 DSD")
    rig.send(item("m1"), kind="mail", fragment="2 mail")
    digest, = rig.tell()
    assert ids(digest) == {"mail": ["m1"], "dsd": [], "ctx": ["r1"]}
    assert peers().format_line(digest) == "2 mail, 1 DSD, ctx 45%"


KINDS = (("beta", "now", 10), ("alpha", "now", 10), ("gamma", "now", 50), ("delta", "after", 70),
         ("omega", "after", 800), ("zeta", "ride", 5000))
ORDER = ["gamma", "alpha", "beta", "omega", "delta", "zeta"]


def test_line_of_six_emitters_has_their_order_and_the_limit():
    """First the kinds with a ``now`` item, then ``after``, then the rest; the oldest first."""
    rig = Rig()
    for kind, when, age in KINDS:
        rig.send(item(f"{kind}-1", when, ago(age)), kind=kind, fragment=kind[0] * 40)
    digest, = rig.step()
    assert [part.kind for part in digest.parts] == ORDER
    assert [part.kind for part in rig.it.view("agent-a").parts] == ORDER
    assert [part.emitter for part in digest.parts] == ORDER
    assert peers().format_line(digest) == f"{'g' * 40}, {'a' * 40}, +4"


# --------------------------------------------------------------------------- #
# test_told_once
# --------------------------------------------------------------------------- #
@pytest.fixture(params=["MemoryStore", "FileStore"])
def reopen(request, tmp_path):
    """Gives the store as a Collector finds it at its first start and after each restart."""
    kept = []

    def store():
        if request.param == "FileStore":
            return peers().FileStore(tmp_path / "marks.json")
        kept.extend([] if kept else [peers().MemoryStore()])
        return kept[0]
    return store


@pytest.mark.parametrize("when", ["now", "after"])
def test_told_once_in_ten_rounds(when):
    rig = Rig()
    found = []
    for _ in range(10):
        rig.send(item("m1", when, ago(5000)))
        found += rig.tell()
        found += rig.walk(30)
    assert told(found) == [["m1"]]


def test_told_once_also_after_a_restart(reopen):
    rig = Rig(reopen())
    for start in range(3):
        rig.send(item("m1"), item("m2", "after", ago(5000)))
        assert told(rig.tell()) == ([["m1", "m2"]] if start == 0 else [])
        assert rig.walk(5) == []
        rig = rig.restarted(reopen())


def test_told_once_the_file_store_is_one_json_file(tmp_path):
    api, path = peers(), tmp_path / "marks.json"
    assert api.FileStore(path).load() == {} and api.MemoryStore().load() == {}
    for data in ({"a": {"b": [1, 2]}}, {"c": "é"}):
        api.FileStore(path).save(data)
        assert api.FileStore(path).load() == data
        assert json.loads(path.read_text(encoding="utf-8")) == data
        assert [found.name for found in tmp_path.iterdir()] == ["marks.json"]


def test_told_once_after_it_fell_out_of_a_cut_list():
    """An ``ok`` frame without it re-opens it only when that frame held everything."""
    rig = Rig()
    young = item("young", "after", ago(1000))
    older = [item(f"m{i:02d}", "after", ago(3000 - i)) for i in range(20)]
    rig.send(young)
    assert told(rig.tell()) == [["young"]]
    rig.send(*older, total=21)
    assert told(rig.tell()) == [[one["id"] for one in older]]
    rig.send(*older[1:], young)
    assert rig.walk(5) == []
    rig.send(*older[1:])
    assert rig.walk(5) == []
    rig.send(*older[1:], young)
    assert told(rig.tell()) == [["young"]]


def test_told_once_a_reopened_item_is_told_again():
    rig = Rig()
    for _ in range(3):
        rig.send(item("m1"))
        assert told(rig.tell()) == [["m1"]]
        rig.send()
        assert rig.tell() == []


@pytest.mark.parametrize("status", ["unreadable", "stopping"])
def test_told_once_a_frame_that_is_not_ok_reopens_nothing(status):
    rig = Rig()
    rig.send(item("m1"))
    assert told(rig.tell()) == [["m1"]]
    rig.send(status=status)
    assert rig.walk(3) == []
    rig.send(item("m1"))
    assert rig.walk(3) == []


@pytest.mark.parametrize("restart", [False, True])
def test_told_once_a_newly_urgent_item_is_told_again(restart, reopen):
    rig = Rig(reopen())
    rig.send(item("m1", "after", ago(5000)))
    assert told(rig.tell()) == [["m1"]]
    rig = rig.restarted(reopen()) if restart else rig
    rig.send(item("m1", "now", ago(5000)))
    assert told(rig.tell()) == [["m1"]]
    assert rig.walk(5) == []


def test_told_once_an_item_that_is_no_longer_urgent_is_not_told_again():
    rig = Rig()
    rig.send(item("m1", "now", ago(5000)))
    assert told(rig.tell()) == [["m1"]]
    rig.send(item("m1", "after", ago(5000)))
    assert rig.walk(5) == []


# --------------------------------------------------------------------------- #
# test_one_line
# --------------------------------------------------------------------------- #
def test_one_line_for_mails_of_15_and_12_minutes():
    rig = Rig()
    rig.send(item("m15", "after", ago(899)), item("m12", "after", ago(720)))
    assert told(rig.tell()) == [["m12", "m15"]]
    assert [rig.at(later(seconds)) for seconds in (180, 181, 900, 1800)] == [[]] * 4


@pytest.mark.parametrize("kind", ["mail", "dsd"])
def test_one_line_that_is_urgent_leaves_a_young_mail_its_own_time(kind):
    """The urgent line counts the mail of one minute, and doesn't tell it."""
    rig = Rig()
    mail, urgent = item("m1", "after", ago(60)), item("u1")
    if kind == "mail":
        rig.send(mail, urgent)
    else:
        rig.send(mail)
        rig.send(urgent, kind=kind)
    digest, = rig.tell()
    assert told([digest]) == [["u1"]]
    assert {part.kind: part.fragment for part in digest.parts}["mail"] == (
        "2 mail" if kind == "mail" else "1 mail")
    assert rig.at(later(839)) == []
    assert told(rig.at(later(840))) == [["m1"]]


# --------------------------------------------------------------------------- #
# test_marks
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("days,again", [(28, []), (31, [["m1"]])])
def test_marks_after_a_restart_days_later(days, again, reopen):
    rig = Rig(reopen())
    rig.send(item("m1"))
    assert told(rig.tell()) == [["m1"]]
    rig.step()
    rig.clock.advance(1, days * DAY)
    rig = rig.restarted(reopen())
    rig.step()
    rig.send(item("m1"))
    assert told(rig.tell()) == again


def test_marks_count_from_the_last_frame_and_not_from_the_telling(reopen):
    rig = Rig(reopen())
    for day in range(25):
        rig.send(item("m1"))
        assert told(rig.tell()) == ([["m1"]] if day == 0 else [])
        rig.step(1, DAY)
    rig.clock.advance(1, 20 * DAY)
    rig = rig.restarted(reopen())
    rig.step()
    rig.send(item("m1"))
    assert rig.tell() == []


def test_marks_stay_while_the_item_of_a_silent_source_is_held():
    rig = Rig()
    rig.send(item("m1"))
    assert told(rig.tell()) == [["m1"]]
    rig.walk(100)
    for _ in range(31):
        assert rig.step(1, DAY) == []
    assert rig.walk(5) == []
    assert rig.held() == {"mail": ["m1"]}
    rig.send(item("m1"))
    assert rig.walk(5) == []


# --------------------------------------------------------------------------- #
# test_ticket
# --------------------------------------------------------------------------- #
def offered(rig: Rig, *items: dict):
    """Send the items and give the one digest of the next step; its ticket is open."""
    rig.send(*items)
    digest, = rig.step()
    return digest


def test_ticket_an_unanswered_digest_comes_again_after_ticket_s():
    rig = Rig()
    first = offered(rig, item("m1"))
    assert rig.walk(59) == []
    again = rig.walk(2)
    assert told(again) == [["m1"]]
    assert again[0].ticket != first.ticket
    assert rig.it.confirmed(first.ticket) is False
    assert rig.it.confirmed(again[0].ticket) is True
    assert rig.it.confirmed(again[0].ticket) is False
    assert rig.walk(130) == []


def test_ticket_s_is_a_setting():
    rig = Rig(ticket_s=10.0)
    offered(rig, item("m1"))
    assert rig.walk(9) == []
    assert told(rig.walk(2)) == [["m1"]]


def test_ticket_runs_on_the_steady_clock():
    rig = Rig()
    offered(rig, item("m1"))
    assert rig.step(1, 3600) == []
    assert rig.walk(50) == []
    assert told(rig.walk(10)) == [["m1"]]


def test_ticket_that_failed_is_offered_at_the_next_step_as_the_item_is_then():
    rig = Rig()
    digest = offered(rig, item("m1", text="Disk 91% full"), item("m2"))
    assert rig.it.failed(digest.ticket) is True
    assert rig.it.failed(digest.ticket) is False
    again = offered(rig, item("m1", text="Disk 95% full"))
    assert [(one.id, one.text) for one in again.parts[0].items] == [("m1", "Disk 95% full")]


def test_ticket_not_known_is_not_open():
    rig = Rig()
    assert [answer("none") for answer in (rig.it.confirmed, rig.it.failed, rig.it.held)] == (
        [False] * 3)


def test_ticket_held_is_not_offered_again_until_it_is_no_longer_held():
    rig = Rig()
    digest = offered(rig, item("m1"))
    for _ in range(5):
        assert rig.walk(50) == []
        assert rig.it.held(digest.ticket) is True
    assert rig.walk(59) == []
    assert told(rig.walk(2)) == [["m1"]]
    assert rig.it.held(digest.ticket) is False


def test_ticket_not_now_is_offered_at_every_step():
    rig = Rig()
    rig.answer = lambda digest: False
    rig.send(item("m1"))
    assert told(rig.walk(10)) == [["m1"]] * 10
    rig.answer = lambda digest: True
    assert told(rig.tell()) == [["m1"]]
    assert rig.walk(5) == []


def test_ticket_after_a_raise_ticket_s_pass_first():
    rig = Rig()

    def refuse(digest):
        raise RuntimeError("the receiver is down")
    rig.answer = refuse
    offered(rig, item("m1"))
    rig.answer = lambda digest: True
    assert rig.walk(59) == []
    assert told(rig.walk(2)) == [["m1"]]


@pytest.mark.parametrize("answer", [True, False])
def test_ticket_nothing_is_marked_without_confirmed(answer, reopen):
    rig = Rig(reopen())
    rig.answer = lambda digest: answer
    for _ in range(3):
        offered(rig, item("m1"))
        rig = rig.restarted(reopen())
        rig.answer = lambda digest: answer
    digest = offered(rig, item("m1"))
    if answer:
        assert rig.it.confirmed(digest.ticket) is True
        assert rig.walk(130) == []


def test_ticket_open_holds_up_no_new_now_item():
    """The new one goes under its own ticket, and each ticket answers for its own items."""
    rig = Rig()
    old = item("m1", "after", ago(5000))
    first = offered(rig, old)
    second = offered(rig, old, item("u1"))
    assert told([first, second]) == [["m1"], ["u1"]]
    assert first.ticket != second.ticket
    assert rig.it.confirmed(second.ticket) is True
    assert rig.it.failed(first.ticket) is True
    assert told(rig.tell()) == [["m1"]]
    assert rig.walk(130) == []


class ShakyStore:
    """A Store that raises while ``down`` names the call; it keeps JSON, as a file would."""

    def __init__(self, *down: str):
        self.down, self.text = set(down), "{}"

    def load(self) -> dict:
        if "load" in self.down:
            raise OSError("the store can't be read")
        return json.loads(self.text)

    def save(self, data: dict) -> None:
        if "save" in self.down:
            raise OSError("the store can't be written")
        self.text = json.dumps(copy.deepcopy(data))


def test_ticket_a_store_that_raises_on_save_loses_no_item():
    """Items are still told, once; the next step that can save does."""
    store = ShakyStore("save")
    rig = Rig(store)
    first = offered(rig, item("m1"))
    rig.it.confirmed(first.ticket)
    assert rig.walk(130) == []
    second = offered(rig, item("m1"), item("m2"))
    assert told([second]) == [["m2"]]
    rig.it.confirmed(second.ticket)
    store.down.clear()
    rig.step()
    rig = rig.restarted()
    rig.send(item("m1"), item("m2"), item("m3"))
    assert told(rig.tell()) == [["m3"]]


def test_ticket_a_store_that_raises_on_load_has_no_marks():
    store = ShakyStore()
    rig = Rig(store)
    assert rig.it.confirmed(offered(rig, item("m1")).ticket) is True
    store.down.add("load")
    rig = rig.restarted()
    rig.send(item("m1"))
    assert told(rig.tell()) == [["m1"]]


def test_ticket_confirmed_saves_before_it_returns():
    store = ShakyStore()
    rig = Rig(store)
    digest = offered(rig, item("m1"))
    before = store.text
    assert rig.it.confirmed(digest.ticket) is True
    assert store.text != before
    rig = rig.restarted()
    rig.send(item("m1"))
    assert rig.walk(3) == []


# --------------------------------------------------------------------------- #
# test_view
# --------------------------------------------------------------------------- #
def some(count: int, when: str = "after", age: float = 5000) -> list:
    return [item(f"s{i}", when, ago(age - i)) for i in range(count)]


def test_view_holds_what_is_open_told_or_not_and_no_closed_item():
    rig = Rig()
    rig.send(item("m1"), item("m2", "after", ago(5)), item("m3", "ride"))
    assert told(rig.tell()) == [["m1", "m3"]]
    assert rig.held() == {"mail": ["m1", "m2", "m3"]}
    rig.send(item("m2", "after", ago(5)))
    assert rig.held() == {"mail": ["m1", "m2", "m3"]}  # as of the last step
    rig.step()
    assert rig.held() == {"mail": ["m2"]}
    assert rig.it.view("agent-a").audience == "agent-a"
    assert rig.held("agent-b") == {}


@pytest.mark.parametrize("count,summary,left", [
    (3, None, ["s0", "s1", "s2"]), (4, "4 dsd", [])])
def test_view_sums_up_above_the_number_of_a_kind(count, summary, left):
    rig = Rig(summary_above={"dsd": 3})
    rig.send(*some(count), kind="dsd")
    rig.send(*some(5), kind="mail")
    digest, = rig.step()
    for shown in (digest, rig.it.view("agent-a")):
        parts = {part.kind: part for part in shown.parts}
        assert (parts["dsd"].summary, parts["dsd"].fragment) == (summary, f"{count} dsd")
        assert ids(shown) == {"dsd": left, "mail": ["s0", "s1", "s2", "s3", "s4"]}
        assert parts["mail"].summary is None


def test_view_sums_up_by_the_total_and_not_by_the_items_sent():
    rig = Rig(summary_above={"dsd": 20})
    rig.send(*some(20), kind="dsd", total=21)
    rig.step()
    assert (rig.part("dsd").items, rig.part("dsd").summary) == ((), "20 dsd")


def test_view_keeps_a_now_item_beside_the_summary():
    rig = Rig(summary_above={"dsd": 3})
    rig.send(item("u1"), *some(3, age=60), kind="dsd")
    digest, = rig.step()
    for shown in (digest, rig.it.view("agent-a")):
        assert ids(shown) == {"dsd": ["u1"]}
        assert shown.parts[0].summary == "4 dsd"


@pytest.mark.parametrize("restart", [False, True])
def test_view_a_summed_up_item_is_not_told_again(restart, reopen):
    """Also when so many are closed that the rest are shown one by one."""
    rig = Rig(reopen(), summary_above={"dsd": 3})
    rig.send(*some(4), kind="dsd")
    assert told(rig.tell()) == [[]]
    rig = rig.restarted(reopen()) if restart else rig
    rig.send(*some(4), kind="dsd")
    assert rig.walk(5) == []
    rig.send(*some(4)[:2], kind="dsd")
    assert rig.walk(130) == []
    assert rig.held() == {"dsd": ["s0", "s1"]}
