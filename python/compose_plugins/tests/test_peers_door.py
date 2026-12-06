"""The door of a Collector: every text field that a sender controls has a length limit, and a
frame with a field over it is a ``bad-frame``, counted, of which nothing is kept or used as a
key. Then what a Collector holds is bounded by a count times the size of a field. And an
emitter that has been silent past its forgetting time makes room for a new one."""
from __future__ import annotations

import time
import tracemalloc
from collections import namedtuple

import pytest

from compose_plugins import runner as R
from compose_plugins.peers.frame import read_frame

from peers_helpers import T0, Rig, frame, item

MIB = 1024 * 1024
MAX_NAME, MAX_INSTANCE = 104, 33   # written here, not read from the code
NAME = "notice/agent-a/mail"


Heard = namedtuple("Heard", "namespace type value")


def keeps_nothing(rig: Rig) -> bool:
    it = rig.it
    return not (it._inbox or it._inbox_keys or it._new or it._held or it._last)


def at_limit(**more) -> dict:
    """A right frame with every text field at its largest."""
    kind, audience = "k" * 32, "a" * 64
    items = [item(f"{n:03d}" + "i" * 125, "ride", text="t" * 60) for n in range(20)]
    return {**frame(*items, kind=kind, audience=audience, emitter="e" * 32,
                    fragment="f" * 40), **more}


def test_a_frame_with_every_text_field_at_its_limit_is_taken():
    rig = Rig()
    value = at_limit()
    assert len(f"notice/{value['audience']}/{value['kind']}") == MAX_NAME
    assert len(value["instance"]) == MAX_INSTANCE
    rig.feed(value)
    rig.step()
    assert (rig.count("accepted"), rig.count("bad-frame")) == (1, 0)


def over(field: str):
    """A frame, and the name it is heard under, with *field* one character over its limit."""
    value = at_limit()
    name = f"notice/{value['audience']}/{value['kind']}"
    if field in ("id", "text", "since", "when"):
        value["items"][0][field] += "x"
        if field == "id":
            value["items"].sort(key=lambda one: (2, one["since"], one["id"]))
    elif field == "name":
        name += "x"
    else:
        value[field] += "x" if field != "instance" else "0"
    return name, value


@pytest.mark.parametrize("field", ["instance", "emitter", "audience", "kind", "status", "as_of",
                                   "fragment", "id", "text", "since", "when", "name"])
def test_a_text_field_over_its_limit_is_a_bad_frame_of_which_nothing_is_kept(field):
    rig = Rig()
    name, value = over(field)
    rig.feed(value, name)
    assert keeps_nothing(rig), "a frame with a field over its limit was kept before its step"
    assert rig.count("bad-frame") == 1
    rig.step()
    assert (rig.count("accepted"), rig.count("bad-frame")) == (0, 1)
    assert keeps_nothing(rig)


@pytest.mark.parametrize("field", ["instance", "emitter", "audience", "kind", "fragment",
                                   "id", "text", "as_of", "since"])
def test_a_field_of_a_quarter_of_a_mebibyte_is_refused_at_the_door(field):
    rig = Rig()
    value = frame(item("m1"))
    if field in ("id", "text", "since"):
        value["items"][0][field] = "x" * 250_000
    else:
        value[field] = "x" * 250_000
    rig.feed(value, NAME)
    assert keeps_nothing(rig) and rig.count("bad-frame") == 1


def test_a_long_name_is_refused_before_it_is_looked_at_any_further():
    rig = Rig()
    rig.feed(frame(item("m1")), "notice/" + "n" * 250_000)
    assert keeps_nothing(rig) and rig.count("bad-frame") == 1


def test_the_limit_of_a_text_field_is_in_characters_not_bytes():
    got = read_frame(NAME, frame(item("m1", text="é" * 60), fragment="é" * 40))
    assert len(got.items[0].text) == 60


def test_a_bad_frame_does_not_take_the_place_of_the_right_one_before_it():
    rig = Rig()
    rig.send(item("m1"))
    name, value = over("instance")
    rig.feed({**value, "audience": "agent-a", "kind": "mail"}, NAME)
    rig.step()
    assert rig.held() == {"mail": ["m1"]} and rig.count("accepted") == 1
    assert rig.count("bad-frame") == 1


def test_a_thousand_names_with_bad_frames_of_250_kib_hold_nothing_before_the_step():
    """The review's probe s1.py: they were held, keyed by the field, until the step."""
    rig = Rig()
    value = frame(item("m1"), instance="x" * 250_000)
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        for n in range(1000):
            for _ in range(4):
                rig.it._hear(Heard(f"notice/a{n}/mail", R.MessageType.STATE, value))
        held, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert keeps_nothing(rig) and rig.count("bad-frame") == 4000
    assert held - before < 1 * MIB, f"{(held - before) / MIB:.1f} MiB held before the step"
    assert peak - before < 4 * MIB, f"{(peak - before) / MIB:.1f} MiB at the peak"


def test_what_is_held_before_a_step_is_bounded_by_a_count_times_a_field():
    """4,000 right frames of the largest size wait: a few MiB, not 1,000."""
    rig = Rig()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for n in range(1000):
            for k in range(4):
                value = at_limit(instance=f"2026-12-06T17:03:22.12{k}Z-{k:08x}",
                                 audience=f"a{n:04d}" + "a" * 58)
                rig.feed(value)
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert len(rig.it._inbox) == 4000 and held < 80 * MIB, f"{held / MIB:.1f} MiB"


# --------------------------------------------------------------------------- #
# An emitter that has been silent longest makes room for a new one
# --------------------------------------------------------------------------- #
def squatters(rig: Rig, count: int = 1000) -> None:
    for n in range(count):
        rig.feed(frame(item("x", "ride"), emitter=f"e{n}", audience=f"a{n}", kind="junk",
                       instance=f"2026-12-06T17:03:22.123Z-{n:08x}"))
        if n % 4 == 3:
            rig.step()
    rig.step()


def test_a_new_emitter_takes_the_place_of_one_silent_past_its_forgetting_time():
    """The review's probe squat.py: 1,000 emitters with one item each, silent for a day."""
    rig = Rig(tick_s=3000.0)
    squatters(rig)
    assert len(rig.it._last) == 1000
    for _ in range(5):                        # 12,000 s: past three periods and 300 s
        rig.step(2400)
    rig.send(audience="operator", kind="disk", emitter="disk")
    rig.step()
    assert "disk" in rig.it._last and len(rig.it._last) <= 1000
    assert rig.count("emitters-evicted") == 1 and rig.count("too-many-emitters") == 0
    assert len(rig.it._held) == 1000, "its items go with it: one name for one emitter"
    gone = [n for n in range(1000) if f"e{n}" not in rig.it._last]
    assert len(gone) == 1 and f"notice/a{gone[0]}/junk" not in rig.it._held
    assert f"e{gone[0]}" not in rig.it.view("operator").conditions


def test_the_emitter_that_has_been_silent_longest_goes_first():
    rig = Rig(tick_s=3000.0)
    for n in range(1000):
        rig.feed(frame(item("x", "ride"), emitter=f"e{n}", audience=f"a{n}", kind="junk",
                       instance=f"2026-12-06T17:03:22.123Z-{n:08x}"))
        rig.step(10)                          # e0 spoke first, e999 last
    for _ in range(5):
        rig.step(2400)
    rig.send(audience="operator", kind="disk", emitter="disk")
    rig.step()
    assert "e0" not in rig.it._last and "e1" in rig.it._last and "e999" in rig.it._last


def test_with_no_emitter_silent_past_its_time_a_new_one_is_refused_as_before():
    rig = Rig(tick_s=3000.0)
    squatters(rig)
    rig.step(10)
    for n in range(5):
        rig.send(audience="operator", kind=f"d{n}", emitter=f"d{n}")
    rig.step(10)
    assert rig.count("too-many-emitters") == 5 and rig.count("emitters-evicted") == 0


def test_an_emitter_in_expects_is_never_evicted_and_not_counted_in_the_limit():
    rig = Rig(tick_s=3000.0, expects=("mail",))
    rig.send(item("m1", "ride"), emitter="mail")
    rig.step()
    squatters(rig, 999)
    for _ in range(5):
        rig.step(2400)
    for n in range(50):
        rig.send(audience=f"o{n}", kind="disk", emitter=f"d{n}")
        rig.step()
    assert "mail" in rig.it._last


def test_a_frame_that_is_refused_for_another_reason_evicts_nobody():
    rig = Rig(tick_s=3000.0)
    squatters(rig)
    for _ in range(5):
        rig.step(2400)
    rig.send(audience="operator", kind="disk", emitter="disk")
    rig.step()
    kept = set(rig.it._last)
    old = frame(emitter="other", audience="operator", kind="disk", as_of=T0,
                instance="2026-12-05T17:03:22.123Z-00000001")
    rig.feed(old)
    rig.step()
    assert rig.count("older-instance") == 1 and set(rig.it._last) == kept
    assert rig.count("emitters-evicted") == 1


def test_an_emitter_that_speaks_again_in_the_step_that_forgot_it_is_kept():
    rig = Rig(tick_s=3000.0)
    squatters(rig)
    for _ in range(5):
        rig.step(2400)
    rig.send(audience="operator", kind="disk", emitter="disk")     # forgets e0, the longest silent
    rig.feed(frame(item("x", "ride"), emitter="e0", audience="a0", kind="junk",
                   instance="2026-12-06T17:03:22.123Z-00000000"))
    rig.step()
    assert "e0" in rig.it._last and "notice/a0/junk" in rig.it._held
    assert rig.count("emitters-evicted") == 2


def test_eviction_costs_a_step_in_proportion_to_what_is_held():
    rig = Rig(tick_s=3000.0)
    squatters(rig)
    for _ in range(5):
        rig.step(2400)
    for n in range(1000):
        rig.feed(frame(emitter=f"n{n}", audience=f"n{n}", kind="junk",
                       instance=f"2026-12-06T17:03:22.123Z-{n:08x}"))
    began = time.monotonic()
    rig.step()
    assert time.monotonic() - began < 1.0
    assert rig.count("emitters-evicted") >= 1000 and len(rig.it._last) <= 1000


# --------------------------------------------------------------------------- #
# The queue of a plug-in: a STATE with a new name in a full queue
# --------------------------------------------------------------------------- #
def test_a_full_queue_does_not_take_new_state_names_past_both_its_limits():
    """The review's probe s2.py: 30,000 distinct names into a limit of 10 and 1 MB. A STATE of a
    new name still goes to the end (the locked queue tests), but only up to twice the limits."""
    import socket
    host_end, child_end = socket.socketpair()
    writer = R._Writer(host_end, [], 10, 300.0, lambda reason: None)
    writer.byte_limit = 1_000_000
    try:
        for n in range(30_000):
            writer.put(f"s/{n}", b"x" * 2000 + b"\n")
        assert len(writer._waits) <= 21 and writer._bytes <= 2_000_000 + 2001
        assert writer._bytes == sum(len(one[1]) for one in writer._waits)
        assert len(writer._oldest) == len({one[0] for one in writer._waits if one[0]})
        assert "s/29999" in {one[0] for one in writer._waits}, "the newest name is kept"
        assert writer.replaced >= 29_970
    finally:
        writer.close()
        host_end.close()
        child_end.close()
