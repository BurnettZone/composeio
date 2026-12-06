"""The limits of the frame and of a Collector: the range of a time in a frame, a line that is
always written, and how many names a Collector holds."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from composebus.bus import ComposeIOBus

from peers_helpers import T0, frame, item, later, peers

WEST, EAST = ZoneInfo("America/New_York"), ZoneInfo("Asia/Tokyo")
FAR = ["0001-01-01T00:00:00.000Z", "1999-12-31T23:59:59.999Z",
       "2200-01-01T00:00:00.001Z", "9999-12-31T23:59:59.999Z"]
EDGES = ["2000-01-01T00:00:00.000Z", "2200-01-01T00:00:00.000Z"]


def collector(tz=None, **settings):
    """A Collector of ``notice/*`` whose ``deliver`` writes the line in the zone ``tz``."""
    p = peers()

    class Lines(p.Collector):
        accepts = ("notice/*",)

        def __init__(self, bus):
            super().__init__(bus, store=p.MemoryStore())
            self.lines, self.errors = [], []

        def deliver(self, digest):
            try:
                self.lines.append(p.format_line(digest, tz=tz))
            except Exception as exc:          # noqa: BLE001 - what the test looks for
                self.errors.append(repr(exc))
                raise
            return self.confirmed(digest.ticket)
    for key, value in settings.items():
        setattr(Lines, key, value)
    bus = ComposeIOBus()
    it = Lines(bus)
    it.start(worker=False)
    return bus, it


def send(bus, value: dict) -> None:
    bus.publish_state(f"notice/{value['audience']}/{value['kind']}", value)


# --------------------------------------------------------------------------- #
# The range of a time in a frame
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("when", FAR)
@pytest.mark.parametrize("field", ["as_of", "since"])
def test_a_time_out_of_range_refuses_the_frame(field, when):
    bus, it = collector()
    one = item("m1", "now")
    value = frame(one) if field == "since" else frame(one, as_of=T0)
    if field == "since":
        value["items"][0]["since"] = when
    else:
        value["as_of"] = when
    send(bus, value)
    it.step(0.0, T0)
    assert it.counts()["bad-frame"] == 1 and it.counts()["accepted"] == 0
    assert it.view("agent-a").parts == ()


@pytest.mark.parametrize("when", EDGES)
@pytest.mark.parametrize("field", ["as_of", "since"])
def test_a_time_at_the_edge_of_the_range_is_taken(field, when):
    bus, it = collector()
    value = frame(item("m1", "now"))
    if field == "since":
        value["items"][0]["since"] = when
    else:
        value["as_of"] = when
    send(bus, value)
    it.step(0.0, T0)
    assert it.counts()["accepted"] == 1 and it.counts()["bad-frame"] == 0


@pytest.mark.parametrize("tz", [WEST, EAST], ids=["west", "east"])
@pytest.mark.parametrize("when", ["0001-01-01T00:00:00.000Z", "9999-12-31T23:59:59.999Z"])
def test_a_far_time_beside_a_good_kind_lets_the_good_line_through(tz, when):
    """An odd emitter with a far ``as_of`` then a ``stopping`` frame: the line of the other kind
    of the same audience still comes."""
    bus, it = collector(tz)
    send(bus, frame(item("d1", "now"), kind="dsd"))
    send(bus, frame(item("r1", "ride"), as_of=T0) | {"as_of": when})
    it.step(0.0, T0)
    send(bus, frame(kind="mail", status="stopping", as_of=later(1)))
    it.step(1.0, later(1))
    send(bus, frame(item("d1", "now"), item("d2", "now", since=later(1)), kind="dsd",
                    as_of=later(2)))
    it.step(2.0, later(2))
    assert not it.errors, it.errors
    assert it.lines == ["1 dsd", "2 dsd"]


# --------------------------------------------------------------------------- #
# format_line writes the mark for any time
# --------------------------------------------------------------------------- #
def view_with(as_of) -> object:
    p = peers()
    far = p.Part("mail", "mail", "2 mail", (), None, as_of, 2)
    good = p.Part("dsd", "dsd", "1 dsd", (), None, None, 1)
    return p.View("agent-a", (good, far), {})


FIRST = datetime(1, 1, 1, tzinfo=timezone.utc)
LAST = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


@pytest.mark.parametrize("tz, as_of, mark", [
    (WEST, FIRST, "00:00Z"), (EAST, LAST, "23:59Z"),     # the zone can't: in UTC
    (EAST, FIRST, None), (WEST, LAST, None)],            # the zone can: in the zone
    ids=["west-first", "east-last", "east-first", "west-last"])
def test_format_line_writes_a_far_mark_in_utc_where_the_zone_cannot(tz, as_of, mark):
    mark = mark or f"{as_of.astimezone(tz):%H:%M}"
    assert peers().format_line(view_with(as_of), tz=tz) == f"1 dsd, 2 mail (as of {mark})"


@pytest.mark.parametrize("as_of", [datetime(2026, 12, 6, 18, 40), "18:40", 5, object()],
                         ids=["no zone", "text", "number", "object"])
def test_format_line_never_raises_for_a_mark(as_of):
    line = peers().format_line(view_with(as_of), tz=WEST)
    assert line.startswith("1 dsd, 2 mail (as of ") and line.endswith(")")


def test_format_line_in_the_zone_for_a_near_time():
    line = peers().format_line(view_with(T0), tz=WEST)
    assert line == "1 dsd, 2 mail (as of 13:40)"


# --------------------------------------------------------------------------- #
# How many names a Collector holds
# --------------------------------------------------------------------------- #
def test_names_limit_default_and_check():
    p = peers()
    assert p.Collector.names_limit == 1000

    class Bad(p.Collector):
        accepts = ("notice/*",)
        names_limit = 0
    with pytest.raises(ValueError, match="names_limit"):
        Bad(ComposeIOBus(), store=p.MemoryStore())


def test_a_new_name_above_the_limit_is_refused_and_counted():
    bus, it = collector(names_limit=3)
    for n in range(5):
        send(bus, frame(item("r", "ride"), audience=f"a{n}"))
    it.step(0.0, T0)
    for n in range(5):                         # the held ones go on; the others stay out
        send(bus, frame(item("r", "ride"), item("s", "ride"), audience=f"a{n}"))
    it.step(1.0, later(1))
    held = [a for a in (f"a{n}" for n in range(5)) if it.view(a).parts]
    assert held == ["a0", "a1", "a2"]
    assert it.counts()["too-many-names"] == 4
    assert it.counts()["accepted"] == 6
    assert len(it.view("a0").parts[0].items) == 2


def test_twenty_thousand_audiences_are_held_up_to_the_limit_and_a_step_is_short():
    bus, it = collector()
    for n in range(20_000):
        send(bus, frame(item("r", "ride"), audience=f"a{n}"))
    assert it.counts()["too-many-names"] == 19_000, "refused when heard, not at the step"
    it.step(0.0, T0)
    assert sum(1 for n in range(20_000) if it.view(f"a{n}").parts) == 1000
    assert it.counts()["too-many-names"] == 19_000
    for n in range(1000):                       # the next round of the held ones
        send(bus, frame(item("r", "ride"), audience=f"a{n}", as_of=later(1)))
    began = time.monotonic()
    it.step(1.0, later(1))
    took = time.monotonic() - began
    print(f"one step at the limit: {took:.3f} s")
    assert took < 0.2


def test_a_step_grows_with_the_names_not_with_their_square():
    """Twenty thousand audiences, each with an item that only rides along: no digest is due,
    and a step looks at each name once."""
    bus, it = collector(names_limit=20_000)
    for n in range(20_000):
        send(bus, frame(item("r", "ride"), audience=f"a{n}"))
    it.step(0.0, T0)                            # take them in
    began = time.monotonic()
    offered = it.step(1.0, later(1))
    took = time.monotonic() - began
    print(f"20,000 names: one step {took:.2f} s")
    assert offered == 0 and it.counts()["accepted"] == 20_000
    assert took < 3.0
