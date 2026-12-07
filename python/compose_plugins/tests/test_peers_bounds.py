"""Nothing that a sender makes grows without bound or stays forever, in a Collector and an
Emitter: how many emitters a Collector holds and when it forgets one, when it forgets a name,
how long a mark of an item that left its frames stays, how large a frame may be, and what an
Emitter does with a wall clock outside the years 2000 to 2200."""
from __future__ import annotations

import gc
import json
import logging
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

import pytest
from composebus.bus import ComposeIOBus

from peers_helpers import T0, Rig, Station, frame, item, peers, told

DAY = 86400


def as_emitter(n: int, *items: dict, **fields) -> dict:
    """A frame under ``notice/agent-a/mail`` from the emitter ``e<n>``, each a later start."""
    return frame(*items, emitter=f"e{n}", instance=f"2026-12-06T17:03:22.123Z-{n:08x}",
                 **fields)


def conditions(rig: Rig) -> dict:
    return dict(rig.it.view("agent-a").conditions)


# --------------------------------------------------------------------------- #
# How many emitters a Collector holds
# --------------------------------------------------------------------------- #
def test_emitters_limit_default_and_check():
    p = peers()
    assert p.Collector.emitters_limit == 1000

    class Bad(p.Collector):
        accepts = ("notice/*",)
        emitters_limit = 0
    with pytest.raises(ValueError, match="emitters_limit"):
        Bad(ComposeIOBus(), store=p.MemoryStore())


def test_a_new_emitter_above_the_limit_is_refused_and_counted():
    rig = Rig(emitters_limit=3)
    for n in range(5):
        rig.feed(as_emitter(n))
        rig.step()                               # at most four frames of a name wait for a step
    assert sorted(conditions(rig)) == ["e0", "e1", "e2"]
    assert rig.count("too-many-emitters") == 2 and rig.count("accepted") == 3
    rig.feed(as_emitter(2, as_of=rig.clock.wall))   # the newest it holds speaks again
    rig.step()
    assert rig.count("accepted") == 4 and rig.count("too-many-emitters") == 2


def test_an_expected_emitter_is_never_kept_out_by_the_limit():
    rig = Rig(emitters_limit=2, expects=("disk",))
    for n in range(3):
        rig.feed(as_emitter(n))
    rig.feed(frame(kind="disk"))
    rig.step()
    assert rig.state("disk") == "live"
    assert rig.count("too-many-emitters") == 1


def test_a_quiet_emitter_without_items_is_forgotten_with_its_condition():
    """Three periods of 30 s and the outage timeout of 300 s: 390 s after its last frame."""
    rig = Rig(emitters_limit=1)
    rig.feed(as_emitter(0))
    rig.step()
    rig.walk(388)
    assert "e0" in conditions(rig) and rig.state("e0") == "silent"
    rig.feed(as_emitter(1))                      # the place is taken
    rig.walk(1)
    assert rig.count("too-many-emitters") == 1
    rig.walk(1)
    assert "e0" not in conditions(rig)
    rig.feed(as_emitter(2))                      # and free again
    rig.walk(1)
    assert sorted(conditions(rig)) == ["e2"]


def test_an_emitter_that_holds_an_item_is_kept_however_quiet():
    rig = Rig(emitters_limit=1)
    rig.feed(as_emitter(0, item("m1", "ride")))
    rig.walk(1000)
    assert rig.state("e0") == "silent" and rig.held() == {"mail": ["m1"]}


def test_an_expected_emitter_is_never_forgotten():
    rig = Rig(expects=("mail",))
    rig.send()
    rig.walk(1000)
    assert rig.state("mail") == "silent"


def test_a_collector_just_back_forgets_no_emitter():
    """An hour away: each emitter has one period to speak before it is judged or forgotten."""
    rig = Rig()
    rig.feed(as_emitter(0))
    rig.step()
    rig.step(3600)
    assert "e0" in conditions(rig)
    rig.walk(29)                                 # one of its periods after the late step
    assert "e0" in conditions(rig)
    rig.feed(as_emitter(0, as_of=rig.clock.wall))
    rig.step(1)
    assert rig.state("e0") == "live"


def test_sixty_thousand_emitters_hold_the_limit_and_memory_stays_flat():
    """Ten thousand new emitters a round, ten under each of a thousand names: four of a name
    wait for a step, the newest heard, and of those a thousand emitters are held."""
    rig = Rig()
    tracemalloc.start()
    try:
        used = []
        for round_ in range(6):
            for n in range(round_ * 10_000, (round_ + 1) * 10_000):
                audience = f"a{n % 1000}"
                rig.bus.publish_state(f"notice/{audience}/mail", as_emitter(
                    n, as_of=rig.clock.wall, audience=audience))
            rig.step()
            gc.collect()
            used.append(tracemalloc.get_traced_memory()[0])
    finally:
        tracemalloc.stop()
    print("bytes traced after each round of 10,000:", used)
    assert len(conditions(rig)) == 1000
    assert rig.count("inbox-dropped") == 36_000
    assert (rig.count("accepted"), rig.count("too-many-emitters")) == (1000, 23_000)
    assert used[-1] - used[1] < 2_000_000, used


def test_sixty_thousand_emitters_under_one_name_leave_four_a_step():
    rig = Rig()
    for round_ in range(6):
        for n in range(round_ * 10_000, (round_ + 1) * 10_000):
            rig.bus.publish_state("notice/agent-a/mail", as_emitter(n, as_of=rig.clock.wall))
        rig.step()
    assert rig.count("inbox-dropped") == 6 * 9_996
    assert rig.count("accepted") + rig.count("older-instance") == 6 * 4
    assert len(conditions(rig)) <= 6 * 4


def test_the_digests_of_a_step_share_one_read_only_mapping_of_conditions():
    """Each digest used to carry its own copy of every condition: audiences times emitters."""
    rig = Rig()
    rig.answer = lambda digest: False            # offered again at each step
    for n in range(500):                         # each its own name: four of a name wait
        rig.feed(as_emitter(n, kind="junk", audience=f"operator{n}"))
    for a in range(64):
        rig.send(item("m1"), audience=f"a{a}")
    digests = rig.step()
    assert len(digests) == 32                    # a step offers 32; the others come next
    assert all(one.conditions is digests[0].conditions for one in digests)
    assert isinstance(digests[0].conditions, MappingProxyType)
    assert len(digests[0].conditions) == 501
    assert rig.it.view("a0").conditions is digests[0].conditions
    following = rig.step()
    assert {one.audience for one in digests + following} == {f"a{a}" for a in range(64)}
    assert all(one.conditions is following[0].conditions for one in following)


# --------------------------------------------------------------------------- #
# When a name is forgotten
# --------------------------------------------------------------------------- #
def test_a_name_without_items_is_forgotten_after_a_day_and_frees_the_limit():
    """Forgotten after a day without a frame, also when no new name asks for room."""
    rig = Rig(names_limit=2)
    for a in ("a0", "a1"):
        rig.send(audience=a)
    rig.send(audience="a2")
    rig.step()
    assert rig.count("too-many-names") == 1
    rig.step(DAY - 100)
    rig.walk(31)                                 # back from the long step; still under a day
    assert sorted(rig.it._held) == ["notice/a0/mail", "notice/a1/mail"]
    rig.step(100)
    rig.walk(31)
    assert not rig.it._held
    for a in ("a2", "a3"):
        rig.send(audience=a)
    rig.step()
    assert (rig.count("too-many-names"), rig.count("names-dropped")) == (1, 0)
    assert rig.count("accepted") == 4


def test_a_name_with_items_is_kept_however_quiet():
    rig = Rig(names_limit=1)
    rig.send(item("m1", "ride"))
    rig.step(3 * DAY)
    rig.walk(31)
    assert rig.held() == {"mail": ["m1"]}


def test_a_ticket_of_a_name_forgotten_meanwhile_is_confirmed():
    """A digest still stands at the receiver (``held``) while its item closed and the name was
    quiet for a day: the answer comes after the name is forgotten."""
    rig = Rig(ticket_s=2 * DAY, names_limit=1)
    digest, = (rig.send(item("m1")), rig.step())[1]
    rig.send()                                   # the item closed: a whole frame without it
    rig.step()
    rig.step(DAY)
    for _ in range(31):
        assert rig.it.held(digest.ticket) is True
        rig.step()
    rig.send(audience="other")                   # the limit of one name is free again
    rig.step()
    assert rig.count("too-many-names") == 0 and rig.held("other") == {}
    assert rig.it.confirmed(digest.ticket) is True


def test_a_name_whose_emitter_was_forgotten_still_ends_its_validity():
    """An ``ok`` frame without items but with ``validity_s``: its emitter is forgotten while
    the name is still held, and a step goes on."""
    rig = Rig()
    rig.send(validity_s=90)
    rig.walk(400)
    assert "mail" not in conditions(rig)
    rig.walk(5)
    rig.send(item("m1"))
    rig.step()
    assert rig.held() == {"mail": ["m1"]}


# --------------------------------------------------------------------------- #
# Marks of items that left the frames
# --------------------------------------------------------------------------- #
def saved_marks(rig: Rig, name: str = "notice/agent-a/mail") -> dict:
    return rig.store.load().get("marks", {}).get(name, {}).get("told", {})


def never_whole(step: int, count: int = 20) -> list:
    """``count`` new urgent items, in a frame whose total is one more: it is never whole."""
    return [item(f"i{step:05d}-{k:02d}") for k in range(count)]


def test_marks_of_items_that_left_a_frame_that_is_never_whole_are_dropped():
    rig = Rig()
    for step in range(40):                       # 10 days, a frame every 6 hours
        items = never_whole(step)
        rig.send(*items, total=21)
        assert told(rig.tell(1)) == [sorted(one["id"] for one in items)]
        rig.clock.advance(0, 6 * 3600)
    marks = saved_marks(rig)
    print("marks kept:", len(marks))
    assert len(marks) <= 20 * 12, len(marks)
    assert all(f"i00039-{k:02d}" in marks for k in range(20))


def test_a_mark_of_an_item_that_left_stays_the_next_day_and_goes_the_day_after():
    rig = Rig()
    rig.send(item("m1"), total=2)
    assert told(rig.tell()) == [["m1"]]
    rig.send(item("m2"), total=2)                # m1 left; the frame isn't whole
    assert told(rig.tell()) == [["m2"]]
    rig.step(1, DAY)
    rig.send(item("m2"), total=2)
    rig.step()
    assert "m1" in saved_marks(rig)
    rig.step(1, DAY)
    rig.send(item("m2"), total=2)
    rig.step()
    assert "m1" not in saved_marks(rig) and "m2" in saved_marks(rig)
    rig.send(item("m1"), item("m2"), total=2)    # back: told again
    assert told(rig.tell()) == [["m1"]]


class CountingStore:
    """A MemoryStore that counts its saves."""

    def __init__(self, data: dict):
        self._inner, self.saves = peers().MemoryStore(), 0
        self._inner.save(data)

    def load(self) -> dict:
        return self._inner.load()

    def save(self, data: dict) -> None:
        self.saves += 1
        self._inner.save(data)


def test_a_frame_touches_only_its_own_marks_and_a_step_without_change_saves_nothing():
    many = {f"old{n:06d}": "now" for n in range(400_000)}
    store = CountingStore({"marks": {"notice/agent-a/mail": {"day": T0.date().isoformat(),
                                                             "told": many}}})
    rig = Rig(store)
    rig.send(item("a"), total=2)
    rig.step()
    rig.it.confirmed(rig.offered[-1].ticket)
    saves = store.saves
    began = time.monotonic()
    for _ in range(100):
        rig.send(item("a"), total=2)
        rig.step()
    took = time.monotonic() - began
    print(f"100 steps beside 400,000 marks: {took:.3f} s")
    assert store.saves == saves
    assert took < 0.5


# --------------------------------------------------------------------------- #
# The size of a frame
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("pad, right", [(250 * 1024, True), (257 * 1024, False),
                                        (16 * 1024 * 1024, False)])
def test_a_frame_larger_than_256_kib_is_a_bad_frame(pad, right):
    rig = Rig()
    value = frame(item("m1"))
    value["pad"] = "x" * pad                     # an unknown field: otherwise ignored
    began = time.monotonic()
    rig.feed(value)
    rig.step()
    assert time.monotonic() - began < 0.5
    assert (rig.count("accepted"), rig.count("bad-frame")) == ((1, 0) if right else (0, 1))


def test_a_frame_of_many_small_values_is_measured_too():
    rig = Rig()
    value = frame(item("m1"))
    value["pad"] = [[n] for n in range(100_000)]
    rig.feed(value)
    rig.step()
    assert rig.count("bad-frame") == 1


# --------------------------------------------------------------------------- #
# An Emitter whose wall clock is outside the years 2000 to 2200
# --------------------------------------------------------------------------- #
@pytest.fixture
def emitter_log(caplog):
    caplog.set_level(logging.ERROR, logger="compose_plugins.peers")
    return lambda: [r.getMessage() for r in caplog.records if "wall clock" in r.getMessage()]


@pytest.mark.parametrize("year", [1970, 1999, 2200])
def test_an_emitter_with_a_wrong_clock_sends_nothing_says_so_and_logs_once_a_minute(
        year, emitter_log):
    station = Station({"operator": peers().State()}).start()
    station.clock.wall = datetime(year, 6, 1, tzinfo=timezone.utc)
    assert station.step() == []
    assert station.step(30) == []                # the next round: counted, not logged
    assert station.it.counts() == {"clock-out-of-range": 2}
    assert len(emitter_log()) == 1 and str(year) in emitter_log()[0]
    station.step(30)
    assert len(emitter_log()) == 2
    assert station.stop() == []                  # nothing was sent: there is nothing to end
    assert station.it.counts() == {"clock-out-of-range": 3}


def test_an_emitter_whose_clock_goes_wrong_sends_no_goodbye():
    station = Station({"operator": peers().State()}).start()
    assert len(station.step()) == 1
    station.clock.wall = datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert station.step(30) == []
    assert station.stop() == []
    assert station.it.counts() == {"clock-out-of-range": 2}


def test_an_emitter_sends_again_once_its_clock_is_set():
    station = Station({"operator": peers().State()}).start()
    station.clock.wall = datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert station.step() == []
    station.clock.wall = T0
    assert station.step(1) == []                 # rounds keep their period
    sent = station.step(29)
    assert [one.name for one in sent] == ["notice/operator/mail"]
    assert sent[0].value["instance"].startswith("2026-12-06T18:40:30.000Z-")
    assert [one.value["status"] for one in station.stop()] == ["stopping"]


@pytest.mark.parametrize("wall", [datetime(2000, 1, 1, tzinfo=timezone.utc),
                                  datetime(2200, 1, 1, tzinfo=timezone.utc)],
                         ids=["first", "last"])
def test_an_emitter_sends_at_both_ends_of_the_range(wall):
    station = Station({"operator": peers().State()}).start()
    station.clock.wall = wall
    assert len(station.step()) == 1
    assert station.it.counts() == {"clock-out-of-range": 0}


def test_an_emitter_with_a_wall_clock_without_a_zone_still_raises():
    station = Station({"operator": peers().State()}).start()
    with pytest.raises(ValueError, match="zone"):
        station.it.step(0.0, datetime(2026, 12, 6))


# --------------------------------------------------------------------------- #
# The names limit when a frame comes in while a step takes the inbox in
# --------------------------------------------------------------------------- #
def test_names_heard_while_a_step_takes_its_inbox_in_are_held_up_to_the_limit():
    """Between a step taking the inbox and holding its names, a sender's thread can hear new
    names that the check at hearing lets in; the step's own check keeps the limit."""
    p = peers()
    bus = ComposeIOBus()

    class Racing(p.Collector):
        accepts = ("notice/*",)
        names_limit = 3
        sent = False

        def deliver(self, digest):
            return True

        def _take(self, name, value, wall):
            if not self.sent:                    # another thread hears three new names now
                self.sent = True
                for n in range(3, 6):
                    bus.publish_state(f"notice/b{n}/mail", frame(audience=f"b{n}"))
            return super()._take(name, value, wall)

    it = Racing(bus, store=p.MemoryStore())
    it.start(worker=False)
    for n in range(3):
        bus.publish_state(f"notice/b{n}/mail", frame(audience=f"b{n}"))
    it.step(0.0, T0)
    it.step(1.0, T0 + timedelta(seconds=1))
    held = [n for n in range(6) if f"notice/b{n}/mail" in it._held]
    assert held == [0, 1, 2]
    assert it.counts()["too-many-names"] == 3


def test_saved_marks_keep_their_form():
    """What a store gets: per name the day, the told ids, and the days that differ."""
    rig = Rig()
    rig.send(item("m1"), total=2)
    rig.tell()
    rig.step(1, DAY)
    rig.send(item("m2"), total=2)
    rig.tell()
    entry = json.loads(json.dumps(rig.store.load()))["marks"]["notice/agent-a/mail"]
    assert entry == {"day": (T0 + timedelta(days=1)).date().isoformat(),
                     "told": {"m1": "now", "m2": "now"},
                     "seen": {"m1": T0.date().isoformat()}}
