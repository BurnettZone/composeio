"""One class of fault, closed row by row: a sender's numbers are clamped on the way in, every
map that it fills has a count limit, and a step costs time in proportion to what is held. The
first three parts are the probes of the third review (marks, tickets, a period of 1e300); the
rest are the other limits that this round adds, each counted when it is hit."""
from __future__ import annotations

import os
import socket
import time
from collections import Counter

import pytest

from compose_plugins import runner as R
from compose_plugins.peers.frame import read_frame
from compose_plugins.peers.store import Marks

from peers_helpers import T0, Rig, frame, item

DAY = 86400.0


def new_ids(step: int, count: int = 20) -> list:
    return [item(f"i{step:05d}-{j:02d}") for j in range(count)]


def emitters(rig: Rig, audience: str = "agent-a") -> list:
    return sorted(rig.it.view(audience).conditions)


def as_emitter(n: int, **fields) -> dict:
    return frame(emitter=f"e{n}", instance=f"2026-12-06T17:03:22.123Z-{n:08x}", **fields)


# --------------------------------------------------------------------------- #
# Marks (the review's probe marks.py)
# --------------------------------------------------------------------------- #
def test_marks_of_a_name_whose_frames_are_never_whole_stay_at_200_the_newest():
    rig = Rig()
    rig.answer = lambda digest: rig.it.confirmed(digest.ticket)
    for step in range(30):
        rig.send(*new_ids(step), total=21)
        rig.step()
    told = rig.it._marks._names["notice/agent-a/mail"][1]
    assert set(told) == {f"i{s:05d}-{j:02d}" for s in range(20, 30) for j in range(20)}
    assert rig.count("marks-dropped") == 30 * 20 - 200


def test_marks_in_all_stay_at_20000_the_name_touched_least_lately_going_first():
    marks = Marks()
    for n in range(150):
        marks.add(f"notice/a{n}/mail", T0.date(), {f"m{j}": "now" for j in range(200)})
    assert (marks._count, marks.dropped) == (20_000, 10_000)
    assert "notice/a49/mail" not in marks._names and "notice/a50/mail" in marks._names
    assert len(marks.to_json()) == 100


def test_saved_marks_above_the_limit_are_cut_at_once_when_loaded():
    data = {"notice/agent-a/mail": {"day": "2026-12-06",
                                    "told": {f"m{j:06d}": "now" for j in range(400_000)}}}
    began = time.monotonic()
    marks = Marks(data)
    assert time.monotonic() - began < 2.0
    assert sorted(marks._names["notice/agent-a/mail"][1])[0] == "m399800"
    assert marks.dropped == 399_800


# --------------------------------------------------------------------------- #
# Tickets (the review's probe tickets.py)
# --------------------------------------------------------------------------- #
def test_open_tickets_stay_at_8_an_audience_and_a_step_does_not_grow_with_them():
    """Nobody answers: tickets stay open for ``ticket_s``. A step looks at the tickets of each
    audience only, and an audience with eight gets no new digest."""
    rig, took = Rig(), []
    for step in range(40):
        for a in range(128):
            rig.send(*new_ids(step), audience=f"a{a}")
        began = time.monotonic()
        rig.step()
        took.append(time.monotonic() - began)
    opened = Counter(ticket.audience for ticket in rig.it._tickets.values())
    assert set(opened.values()) == {8}
    print(f"steps: first {took[0]:.3f} s, last {took[-1]:.3f} s, longest {max(took):.3f} s")
    assert max(took) < 0.5


def test_a_step_offers_32_digests_and_the_next_goes_on_with_the_others():
    rig = Rig()
    rig.answer = lambda digest: False
    for a in range(70):
        rig.send(item("m1"), audience=f"a{a}")
    turns = [[one.audience for one in rig.step()] for _ in range(3)]
    assert turns[0] == [f"a{a}" for a in range(32)]
    assert turns[1] == [f"a{a}" for a in range(32, 64)]
    assert turns[2] == [f"a{a}" for a in (*range(64, 70), *range(26))]


# --------------------------------------------------------------------------- #
# A sender's own numbers (the review's probes singlename.py and period.py)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("field, sent, taken", [
    ("period_s", 1e-9, 0.5), ("period_s", 0.4999, 0.5), ("period_s", 0.5, 0.5),
    ("period_s", 3600, 3600), ("period_s", 3600.5, 3600.0), ("period_s", 1e300, 3600.0),
    ("period_s", 10 ** 30, 3600.0), ("total", 10 ** 18, 1_000_000), ("total", 1, 1),
    ("validity_s", 1e300, 30 * DAY), ("validity_s", 90, 90)])
def test_a_number_outside_its_range_is_clamped_and_the_frame_says_so(field, sent, taken):
    got = read_frame("notice/agent-a/mail", frame(item("m1"), **{field: sent}))
    assert getattr(got, field) == taken
    assert got.clamped == (sent != taken)


def test_after_s_is_clamped_to_30_days_and_validity_to_three_clamped_periods():
    value = frame(item("m1", "after", T0, after_s=1e300), period_s=0.25, validity_s=0.75)
    got = read_frame("notice/agent-a/mail", value)
    assert (got.items[0].after_s, got.period_s, got.validity_s) == (30 * DAY, 0.5, 1.5)


def test_a_clamped_frame_counts_once_and_is_taken():
    rig = Rig()
    rig.send(item("m1", "ride"), period_s=1e300, total=10 ** 18)
    rig.step()
    assert (rig.count("accepted"), rig.count("clamped")) == (1, 1)


def test_a_thousand_emitters_with_a_period_of_1e300_are_forgotten_within_hours():
    """One name, one kind: they filled the emitters limit. Three clamped periods and the outage
    timeout later they are gone, and a real emitter is taken."""
    rig = Rig(tick_s=3000.0)                      # steps of 2,400 s are no absence
    for n in range(1000):
        rig.feed(as_emitter(n, period_s=1e300, audience="operator", kind="junk"))
        if n % 4 == 3:
            rig.step()
    assert len(emitters(rig, "operator")) == 1000 and rig.count("clamped") == 1000
    for _ in range(5):
        rig.step(2400)
    assert emitters(rig, "operator") == []
    rig.send(audience="operator", kind="disk")
    rig.step()
    assert emitters(rig, "operator") == ["disk"] and rig.count("too-many-emitters") == 0


def test_a_thousand_names_with_a_period_of_1e300_are_forgotten_after_a_day_also_when_away():
    """Back after an absence a Collector waits one period of each emitter before it forgets:
    one clamped period, not the sender's 1e300 s."""
    rig = Rig()
    for n in range(1000):
        rig.send(audience=f"a{n}", kind="junk", emitter=f"e{n}", period_s=1e300)
    rig.step()
    assert len(rig.it._held) == 1000
    rig.step(DAY + 10)                            # away for a day
    for _ in range(925):                          # 3,700 s in steps that are no absence
        rig.step(4)
    assert not rig.it._held and emitters(rig) == []


def test_a_new_name_takes_the_place_of_the_one_quiet_longest_once_that_is_silent():
    """Names that hold items aren't forgotten by time; at the limit, a new name takes the place
    of the name quiet longest, but only once that is silent by its clamped period."""
    rig = Rig(names_limit=3, tick_s=3000.0)
    for a in ("a0", "a1", "a2", "b"):
        rig.send(item("r", "ride"), audience=a, period_s=1e300)
        rig.step()
    assert rig.count("too-many-names") == 1
    for _ in range(5):
        rig.step(2400)
    rig.send(item("r", "ride"), audience="a1", period_s=1e300)
    rig.step()
    for a in ("b", "c", "d"):
        rig.send(item("r", "ride"), audience=a, period_s=1e300)
        rig.step()
    held = sorted(name.split("/")[1] for name in rig.it._held)
    assert held == ["a1", "b", "c"]
    assert (rig.count("names-dropped"), rig.count("too-many-names")) == (2, 2)


# --------------------------------------------------------------------------- #
# The inbox
# --------------------------------------------------------------------------- #
def test_four_frames_of_a_name_wait_for_a_step_and_older_ones_are_dropped_and_counted():
    rig = Rig()
    for n in range(10):
        rig.feed(as_emitter(n))
    rig.step()
    assert rig.count("inbox-dropped") == 6
    assert emitters(rig) == ["e6", "e7", "e8", "e9"]


def test_the_inbox_holds_four_times_names_limit_the_oldest_heard_going_first():
    rig = Rig(names_limit=2)
    for a in ("a0", "a1"):
        rig.send(audience=a)
    rig.step()
    rig.step(100)
    rig.walk(31)                                  # both silent: room for two new names
    for audience in ("b0", "b1", "a0", "a1"):
        for n in range(4):
            rig.feed(as_emitter(n, audience=audience, as_of=rig.clock.wall))
    assert len(rig.it._inbox) == 8 and rig.count("inbox-dropped") == 8
    assert {key[0] for key in rig.it._inbox} == {"notice/a0/mail", "notice/a1/mail"}


# --------------------------------------------------------------------------- #
# The host runner
# --------------------------------------------------------------------------- #
def plugin() -> R.SubprocessPlugin:
    return R.SubprocessPlugin(domain="printer", entry="printer.plugin:P", sys_path=["/x"],
                              config={}, bus=None, publishes=set(), subscribes=set(),
                              on_status=lambda status: None)


def test_a_status_in_the_plugin_s_own_words_is_cut_to_1000_characters():
    one = plugin()
    one._set("degraded(" + "r" * 1_000_000 + ")")
    assert len(one.status) == 1000 and one.status.startswith("degraded(rrr")
    one._set("degraded(short)")
    assert one.status == "degraded(short)"


def test_the_last_words_of_a_child_are_read_without_waiting_and_at_most_64_kib(tmp_path):
    reading, writing = os.pipe()
    with os.fdopen(reading, "rb") as stream:
        began = time.monotonic()
        assert R.last_words(stream) == b""        # a grandchild keeps the pipe open: no wait
        assert time.monotonic() - began < 1.0
        os.write(writing, b"Traceback\nValueError: boom\n")
        assert R.last_words(stream) == b"Traceback\nValueError: boom\n"
    os.close(writing)
    (tmp_path / "err").write_bytes(b"x" * 300_000)
    with open(tmp_path / "err", "rb") as stream:
        assert len(R.last_words(stream)) == 64 * 1024


def puts_into_a_full_queue(limit: int) -> float:
    host_end, child_end = socket.socketpair()
    try:
        writer = R._Writer(host_end, [], limit, 300.0, lambda reason: None)  # never started
        for n in range(limit):
            writer.put(f"s/{n}", b"x\n")
        began = time.monotonic()
        for n in range(2000):
            writer.put(f"s/{n % 50}", b"y\n")
            writer.put(None, b"e\n")
        assert len(writer._waits) == limit and writer.dropped == 2000
        return time.monotonic() - began
    finally:
        host_end.close()
        child_end.close()


def test_a_put_into_a_full_queue_costs_the_same_however_many_wait():
    small, large = puts_into_a_full_queue(200), puts_into_a_full_queue(20_000)
    print(f"4,000 puts: {small:.4f} s with 200 waiting, {large:.4f} s with 20,000")
    assert large < 0.2 + 5 * small



def test_a_frame_refused_for_its_emitter_takes_no_name_s_place():
    rig = Rig(names_limit=1, emitters_limit=1)
    rig.send(item("r", "ride"), audience="a0", emitter="e0")
    rig.step()
    rig.step(100)
    rig.walk(31)                                  # a0 is silent: it could give its place
    rig.send(item("r", "ride"), audience="a1", emitter="e1")
    rig.step()
    assert rig.count("too-many-emitters") == 1 and rig.count("names-dropped") == 0
    assert list(rig.it._held) == ["notice/a0/mail"]
