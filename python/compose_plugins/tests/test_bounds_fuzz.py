"""The instrument for one class of fault: something a sender gives makes the host or a Collector
hold more, or work longer, without bound.

Random misbehaving senders, 1 to 64 of them, drive the real Collector, the real host runner with
a real child process, and the real writer queue of a plug-in. They choose names, ids, kinds and
emitters at random, send numbers at their extremes and beyond, flood, fall silent and start
again. After every step each count must be within its limit, the memory that the Collector holds
within a fixed bound, and the step within a fixed time. The memory is the resident size of this
process, measured after every step: what grows without bound shows there, whatever holds it.

The numbers that the code promises are written here, not read from the code, so that a limit
taken out of the code can't take its check with it. The seeds are fixed. ``FUZZ_SCALE`` makes
every part that many times longer; the long run is 20.

The memory is measured where a fault shows, not only after a step: the resident size after the
sends and before the step, and, in the tests with the largest fields, the peak of each single
hear and step (``tracemalloc``). The senders include ones that send every text field at its
limit and over it, and the squat: emitters that hold an item and fall silent while new ones ask.
``test_bounds_faults.py`` plants, one at a time, a fault for each cap and clamp and wants this
file red on each."""
from __future__ import annotations

import contextlib
import copy
import functools
import gc
import json
import logging
import os
import random
import socket
import subprocess
import sys
import threading
import time
import tracemalloc
import zlib
from collections import Counter, namedtuple
from datetime import datetime, timedelta, timezone

import psutil
import pytest
from composebus.transport import MessageType

from compose_plugins import runner as R, weight as W
from compose_plugins.peers import Collector, MemoryStore, Watchdog
from compose_plugins.peers import frame as F

from phost_helpers import bench, notice, raw_line  # noqa: F401 - bench is a fixture

SCALE = int(os.environ.get("FUZZ_SCALE", "1"))
T0 = datetime(2026, 12, 6, 18, 40, tzinfo=timezone.utc)
MIB = 1024 * 1024

# What the code promises (README, CHANGELOG); each is checked after every step.
NAMES_LIMIT = EMITTERS_LIMIT = 1000
MARKS_PER_NAME, MARKS_ALL = 200, 20_000
TICKETS_PER_AUDIENCE, DIGESTS_PER_STEP = 8, 32
INBOX_PER_NAME = 4                             # and four times names_limit in all
PERIOD_MIN, PERIOD_MAX = 0.5, 3600.0
LONGEST = 30 * 86400.0                         # validity_s and after_s
TOTAL_MAX = 1_000_000
QUIET_EMITTER_S = 3 * PERIOD_MAX + 300.0      # an emitter without items is gone after this
QUIET_NAME_S = 86400.0                        # a name without items is gone after this
AUDIENCES_PER_KIND, KEPT = 64, 100
STATUS_MAX = 1000
STEP_S_MAX = 1.0                              # one step, whatever the senders do
MEMORY_MAX = 192 * MIB                        # what this process may grow by in one run
PUTS_S_MAX = 0.25                             # a thousand puts into a full queue
HEAR_PEAK_MAX = 2 * MIB                       # what one hear may take at its peak, however sent
STEP_PEAK_MAX = 64 * MIB                      # what one step may take at its peak
HELD_MAX = 64 * MIB                           # what 4,000 frames waiting may hold, before the step
WORK_CHARS_MAX = 128                          # the longest text that any check or parse is given
NOTICE_MAX = 256 * 1024                       # the longest notice line a host takes from a child
NAME_SHOWN = 200                              # a refused name, kept and logged cut to this
WEIGHT_MAX = 64 * 1024                        # what a message of a child may weigh decoded
BUS_LOG = 1000                                # the messages that the host bus keeps in its log
LAST_WORDS_MAX = 64 * 1024                    # what is read of a child's error output
#: the limit of each text that a sender controls, in characters (as the README says)
LIMITS = {"instance": 33, "emitter": 32, "audience": 64, "kind": 32, "fragment": 40,
          "id": 128, "text": 60, "as_of": 24, "since": 24}

KINDS = ["mail", "dsd", "disk", "watch", "junk", "ctx", "a", "z9", "k" * 32]
EXTREMES = [1e-300, 1e-9, 0.01, 0.4999, 0.5, 1, 30, 3600, 3600.5, 1e6, 1e300, 10 ** 30]
MODES = ["honest", "new-ids", "emitters", "audiences", "huge", "tiny", "instances", "bad",
         "items-then-silent", "maxfields", "overfields", "squat"]
Message = namedtuple("Message", "namespace type value")


@pytest.fixture(autouse=True)
def quiet_logs():
    """The receivers raise on purpose; their log lines would be kept by pytest, and counted."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{moment.microsecond // 1000:03d}Z"


def largest(value: dict) -> dict:
    """*value* with every text of it at its limit (a right frame)."""
    value = dict(value, emitter=value["emitter"].ljust(LIMITS["emitter"], "e"),
                 fragment="f" * LIMITS["fragment"])
    if value["items"]:
        order = lambda x: (("now", "after", "ride").index(x["when"]), x["since"], x["id"])
        value["items"] = sorted(({**one, "id": one["id"].ljust(LIMITS["id"], "i"),
                                  "text": "t" * LIMITS["text"]} for one in value["items"]),
                                key=order)
    return value


def too_long(value: dict, field: str, size: int) -> dict:
    """*value* with the text *field* of it *size* characters long, and nothing else wrong."""
    value = copy.deepcopy(value)
    if field in ("id", "text", "since"):
        value["items"] = value["items"] or [{"id": "m1", "when": "ride", "text": "",
                                             "since": value["as_of"]}]
        value["items"][0][field] = (value["items"][0][field] + "0" * size)[:size] if (
            field == "since") else "x" * size
        value["total"] = max(value["total"], len(value["items"]))
    elif field == "instance":
        value["instance"] = value["instance"][:24] + "-" + "0" * (size - 25)
    elif field == "items":                     # more than 20, right in all else
        value["items"] = [{"id": f"m{j:03d}", "when": "ride", "text": "", "since": value["as_of"]}
                          for j in range(size)]
        value["total"] = size
    elif field == "pad":                       # a field no one reads: the frame, not the field
        value["pad"] = "p" * size
    elif field == "as_of":
        value["as_of"] = value["as_of"] + "0" * (size - 24)
    else:
        value[field] = field[0] * size
    return value


def overfield(rng: random.Random, name: str, value: dict) -> tuple:
    """A frame as it is, or one text of it over its limit by one or to a quarter of a MiB."""
    if rng.random() < 0.5:
        return name, value
    field = rng.choice([*LIMITS, "pad"])
    size = rng.choice((LIMITS.get(field, 300_000) + 1, 250_000))
    return name, too_long(value, field, size)


# --------------------------------------------------------------------------- #
# The senders
# --------------------------------------------------------------------------- #
class Sender:
    """One sender with its own way of misbehaving; ``mode`` says which."""

    def __init__(self, rng: random.Random, n: int, wall: datetime):
        self.rng, self.n, self.serial = rng, n, 0
        self.mode, self.kind = rng.choice(MODES), rng.choice(KINDS)
        self.audiences = [f"a{n}-{k}" for k in range(rng.choice((1, 3, 64)))]
        if self.mode in ("maxfields", "overfields"):
            self.audiences = [f"a{n}-{k}".ljust(LIMITS["audience"], "a") for k in range(3)]
        self.silent_until, self.fan, self.period = 0, 12, 30
        self.start(wall)

    def start(self, wall: datetime) -> None:
        """A new run: a new instance, sometimes an older one than before."""
        moment = wall - timedelta(seconds=self.rng.choice((0, 0, 0, 86400)))
        self.instance = f"{utc(moment)}-{self.rng.getrandbits(32):08x}"

    def number(self, usual: float) -> float:
        if self.mode in ("huge", "tiny", "bad") or self.rng.random() < 0.05:
            pick = self.rng.choice(EXTREMES)
            return {"huge": max(pick, 1e300), "tiny": min(pick, 1e-9)}.get(self.mode, pick)
        return usual

    def items(self, wall: datetime) -> list:
        self.serial += 1
        if self.mode == "squat":              # one item, which holds the emitter
            return [{"id": f"q{self.serial}", "when": "ride", "text": "",
                     "since": utc(wall - timedelta(seconds=5))}]
        count = self.rng.choice((0, 1, 3, 20)) if self.mode != "new-ids" else 20
        fresh = self.mode in ("new-ids", "instances") or self.rng.random() < 0.3
        made = []
        for j in range(count):
            when = self.rng.choice(("now", "after", "ride"))
            one = {"id": f"i{self.serial}-{j}" if fresh else f"s{j}", "when": when, "text": "",
                   "since": utc(wall - timedelta(seconds=self.rng.choice((0, 5, 4000))))}
            if when == "after":
                one["after_s"] = self.number(self.rng.choice((0, 10, 900)))
            made.append(one)
        return sorted(made, key=lambda x: (("now", "after", "ride").index(x["when"]),
                                           x["since"], x["id"]))

    def frame(self, audience: str, wall: datetime) -> dict:
        items = self.items(wall)
        status = self.rng.choice(("ok",) * 8 + ("unreadable", "stopping"))
        if status != "ok":
            items = []
        value = {"v": 1, "emitter": self.emitter(), "instance": self.instance,
                 "audience": audience, "kind": self.kind, "period_s": self.number(self.period),
                 "status": status, "as_of": utc(wall), "fragment": "", "items": items,
                 "total": len(items) + (1 if self.mode == "new-ids" and items else 0)}
        if self.mode == "huge" or self.rng.random() < 0.05:
            value["total"] = self.rng.choice((10 ** 18, 10 ** 7, len(items))) if items else 0
        if self.rng.random() < 0.1:
            value["validity_s"] = self.rng.choice((3 * value["period_s"], 1e300, 89))
        if self.mode in ("maxfields", "overfields") and status == "ok":
            value = largest(value)
        return self.spoil(value)

    def emitter(self) -> str:
        if self.mode in ("emitters", "squat"):
            return f"e{self.n}x{self.rng.getrandbits(24)}"
        return f"e{self.n}"

    def spoil(self, value: dict) -> dict:
        """A bad sender breaks a rule now and then."""
        if self.mode != "bad" or self.rng.random() < 0.5:
            return value
        key, wrong = self.rng.choice([("period_s", float("nan")), ("period_s", -1),
                                      ("total", True), ("v", 2), ("pad", "x" * 300_000),
                                      ("pad", "y" * 100_000), ("as_of", "1970-01-01T00:00:00.000Z"),
                                      ("items", [{"id": ""}] * 25)])
        return {**value, key: wrong}

    def sends(self, step: int, wall: datetime) -> list:
        """``(name, value)`` of what it sends at this step."""
        if step < self.silent_until:
            return []
        if self.mode == "items-then-silent" and self.serial > 2:
            self.silent_until = step + self.rng.choice((50, 10 ** 9))
        if self.mode == "squat" and self.serial > 30:
            self.silent_until = step + 10 ** 9     # holds its items for good, silent
        if self.rng.random() < 0.02:
            self.start(wall)
        audiences = self.rng.sample(self.audiences, min(len(self.audiences), self.fan))
        if self.mode == "audiences":
            audiences = [f"b{self.n}-{self.rng.getrandbits(30)}" for _ in range(12)]
        repeat = {"instances": 6, "emitters": 4, "squat": 4}.get(self.mode, 1)
        out = []
        for audience in audiences:
            for _ in range(repeat):
                if self.mode in ("instances", "emitters", "squat"):
                    self.start(wall)
                out.append((f"notice/{audience}/{self.kind}", self.frame(audience, wall)))
        if self.mode == "overfields":
            out = [one for name, value in out for one in [overfield(self.rng, name, value)]]
        return out


# --------------------------------------------------------------------------- #
# A bus that keeps nothing, and the receiver
# --------------------------------------------------------------------------- #
class Wire:
    """Hands each message to the listeners, as ``on_message`` does, and keeps nothing: so the
    memory measured is the Collector's own."""

    def __init__(self):
        self.listeners = []

    def on_message(self, listener) -> None:
        self.listeners.append(listener)

    def off_message(self, listener) -> None:
        self.listeners.remove(listener)

    def subscribe_pattern(self, *_) -> None:
        """Nothing to fetch."""

    unsubscribe_pattern = register_namespace = publish_state = subscribe_pattern

    def send(self, name: str, value) -> None:
        for listener in list(self.listeners):
            listener(Message(name, MessageType.STATE, value))


class Answers:
    """What a receiver does with a digest, at random: answers at once, later, never, False, or
    raises. Mixed into a Collector by :func:`receiver`."""

    accepts = ("notice/*",)
    expects = ("e0", "disk")
    tick_s = 600.0                               # steps up to 50 minutes apart are no absence
    ticket_s = 3600.0                            # tickets pile up to their cap
    rng: random.Random
    later: list

    def deliver(self, digest):
        if digest.audience == "deaf":
            return True
        pick = self.rng.random()
        if pick < 0.4:
            return self.confirmed(digest.ticket)
        if pick < 0.75:
            self.later.append(digest.ticket)
            return True
        if pick < 0.9:
            return False
        if pick < 0.95:
            raise ValueError("the receiver fails")
        return "maybe"

    def answer_later(self) -> None:
        keep = []
        for ticket in self.later[-500:]:
            pick = self.rng.random()
            if pick < 0.2:
                self.confirmed(ticket)
            elif pick < 0.3:
                self.failed(ticket)
            elif pick < 0.6:
                keep.append(ticket if self.held(ticket) else None)
            else:
                keep.append(ticket)
        self.later[:] = [one for one in keep if one]


def receiver(base: type, rng: random.Random) -> type:
    """A Collector (or Watchdog) whose receiver answers at random."""
    return type("Fuzzed", (Answers, base), {"rng": rng, "later": []})


# --------------------------------------------------------------------------- #
# The checks after every step
# --------------------------------------------------------------------------- #
def audience_of(ticket) -> "str | None":
    found = getattr(ticket, "audience", None)
    return found or next((name.split("/")[1] for name in ticket.tells), None)


def numbers_problems(c) -> list:
    out = []
    for name, held in c._held.items():
        for frame in {id(f): f for f in (held.newest, held.ok) if f}.values():
            if not PERIOD_MIN <= frame.period_s <= PERIOD_MAX:
                out.append(f"{name}: period_s {frame.period_s} taken as it came")
            if frame.total > TOTAL_MAX or (frame.validity_s or 0) > LONGEST:
                out.append(f"{name}: total {frame.total} or validity {frame.validity_s}")
            if any((one.after_s or 0) > LONGEST for one in frame.items):
                out.append(f"{name}: an after_s above {LONGEST}")
    return out


def count_problems(c) -> list:
    out = []
    limit = len(set(c.expects)) + c.emitters_limit
    if len(c._held) > c.names_limit or len(c._last) > limit or len(c._conditions) > limit:
        out.append(f"held {len(c._held)}, emitters {len(c._last)}, {len(c._conditions)}")
    marks = [len(entry[1]) for entry in c._marks._names.values()]
    if max(marks, default=0) > MARKS_PER_NAME or sum(marks) > MARKS_ALL:
        out.append(f"marks: {max(marks, default=0)} under one name, {sum(marks)} in all")
    tickets = Counter(audience_of(one) for one in c._tickets.values())
    if max(tickets.values(), default=0) > TICKETS_PER_AUDIENCE:
        out.append(f"open tickets of one audience: {tickets.most_common(1)}")
    return out


def quiet_problems(c, steady: float) -> list:
    """What is quiet longer than the clamped numbers allow, and holds nothing, is gone."""
    holding = set(c.expects)
    out = []
    for name, held in c._held.items():
        if held.items:
            holding.update((held.newest.emitter, held.ok.emitter))
        elif steady - held.heard >= QUIET_NAME_S:
            out.append(f"name {name} quiet for {steady - held.heard:.0f} s is still held")
    for emitter, last in c._last.items():
        if emitter not in holding and steady - last.heard >= QUIET_EMITTER_S:
            out.append(f"emitter {emitter} quiet for {steady - last.heard:.0f} s is still held")
    return out[:3]


def inbox_problems(c) -> list:
    names = Counter(key[0] for key in c._inbox)
    if len(c._inbox) > INBOX_PER_NAME * c.names_limit or max(
            names.values(), default=0) > INBOX_PER_NAME:
        return [f"inbox {len(c._inbox)}, under one name {max(names.values(), default=0)}"]
    return []


class Measure:
    """Memory and time of the steps of one Collector."""

    def __init__(self):
        self.process = psutil.Process()
        self.base = self.process.memory_info().rss
        self.peak_step = self.peak_memory = 0.0

    def held(self) -> list:
        """The resident size after the sends and before the step, when the frames wait."""
        grown = self.process.memory_info().rss - self.base
        self.peak_memory = max(self.peak_memory, grown)
        return ([f"memory held before a step grew {grown / MIB:.0f} MiB"]
                if grown > MEMORY_MAX else [])

    def step(self, c, steady: float, wall: datetime) -> list:
        began = time.monotonic()
        offered = c.step(steady, wall)
        took = time.monotonic() - began
        grown = self.process.memory_info().rss - self.base
        self.peak_step, self.peak_memory = max(self.peak_step, took), max(self.peak_memory, grown)
        out = [f"a step took {took:.2f} s"] if took > STEP_S_MAX else []
        out += [f"a step offered {offered} digests"] if offered > DIGESTS_PER_STEP else []
        return out + ([f"memory grew {grown / MIB:.0f} MiB"] if grown > MEMORY_MAX else [])


# --------------------------------------------------------------------------- #
# The run of a Collector
# --------------------------------------------------------------------------- #
class Run:
    """One seed: its senders, its clocks, its Collector."""

    def __init__(self, seed: int, senders: int, base: type = Collector, limit: int = 0):
        self.rng = random.Random(seed)
        self.wire, self.steady, self.wall, self.step_no = Wire(), 0.0, T0, 0
        self.senders = [Sender(self.rng, n, T0) for n in range(senders)]
        self.senders[0].mode, self.senders[0].audiences = "new-ids", ["a0-0"]  # fills marks
        deaf, flood = Sender(self.rng, senders, T0), Sender(self.rng, senders + 1, T0)
        deaf.mode, deaf.audiences = "new-ids", ["deaf"]      # its tickets are never answered
        flood.mode, flood.audiences = "emitters", [f"flood{k}" for k in range(64)]
        flood.fan, flood.period = 64, 3600                    # first in, so its names are held
        self.senders = [flood, *self.senders, deaf]
        made = receiver(base, self.rng)
        if limit:                                # a small Collector, whose limits come soon
            made.names_limit, made.emitters_limit = limit, 4 * limit
        self.c = made(self.wire, store=MemoryStore())
        self.c.start(worker=False)
        self.measure, self.reached = Measure(), set()

    def note(self) -> None:
        """Which limits this run has reached: an instrument that never reaches one can't see
        it taken out."""
        c = self.c
        marks = max((len(entry[1]) for entry in c._marks._names.values()), default=0)
        tickets = Counter(audience_of(one) for one in c._tickets.values())
        self.reached.update(key for key, hit in (
            ("names", len(c._held) == c.names_limit),
            ("emitters", len(c._last) >= c.emitters_limit),
            ("marks", marks == MARKS_PER_NAME),
            ("tickets", max(tickets.values(), default=0) == TICKETS_PER_AUDIENCE)) if hit)
        self.reached.update(key for key, count in c.counts().items() if count)

    def advance(self, seconds: float) -> list:
        self.steady += seconds
        self.wall += timedelta(seconds=seconds)
        self.step_no += 1
        found = inbox_problems(self.c)
        if len(self.c._inbox) == INBOX_PER_NAME * self.c.names_limit:
            self.reached.add("inbox-all")
        found += self.measure.step(self.c, self.steady, self.wall)
        self.c.answer_later()
        self.note()
        found += count_problems(self.c) + numbers_problems(self.c)
        return found + quiet_problems(self.c, self.steady)

    def round(self) -> list:
        for sender in self.senders:
            for name, value in sender.sends(self.step_no, self.wall):
                self.wire.send(name, value)
        found = self.measure.held()
        return found + self.advance(self.rng.choice((1.0, 1.0, 1.0, 30.0, 2400.0)))

    def silence(self, seconds: float) -> list:
        """Nobody sends for *seconds*; steps 2,400 s apart, so the Collector is never away."""
        found = []
        while seconds > 0:
            found += self.advance(min(seconds, 2400.0))
            seconds -= 2400.0
        return found

    def fresh(self) -> list:
        """A new name after a long silence of all: it is held at its second frame, however
        full the Collector was of names that hold items."""
        sender = Sender(self.rng, 10_000 + self.step_no, self.wall)
        sender.mode, sender.audiences = "honest", [f"fresh{self.step_no}"]
        name = f"notice/fresh{self.step_no}/{sender.kind}"
        found = []
        for _ in range(2):
            value = sender.frame(sender.audiences[0], self.wall)
            value.update(status="ok", period_s=30, items=[], total=0)
            self.wire.send(name, value)
            found += self.advance(1.0)
        found += [] if name in self.c._held else [f"fresh name {name} is kept out"]
        return found + ([] if sender.emitter() in self.c._last else [
            f"fresh emitter {sender.emitter()} is kept out by silent ones that hold items"])


def drive(seed: int, senders: int, steps: int, base: type = Collector, limit: int = 0) -> Run:
    run = Run(seed, senders, base, limit)
    for step in range(steps):
        found = run.round()
        if step % 60 == 59:
            found += run.silence(QUIET_EMITTER_S + 2400.0) + run.fresh()
        if step % 80 == 79:
            found += run.silence(QUIET_NAME_S + 2400.0)
        assert not found, f"seed {seed}, step {step}: {found[:4]}"
    print(f"seed {seed}: {senders} senders, {steps} steps, longest step "
          f"{run.measure.peak_step:.3f} s, memory +{run.measure.peak_memory / MIB:.1f} MiB, "
          f"counts {run.c.counts()}")
    return run


CROWD = {"names", "emitters", "clamped", "names-dropped", "too-many-names",
         "inbox-dropped", "bad-frame", "newer-version", "older-instance", "too-many-emitters"}


@pytest.mark.parametrize("seed, senders, limit, reaches", [
    (1, 64, 0, CROWD), (2, 64, 0, CROWD), (3, 17, 50, CROWD | {"inbox-all"}),
    (4, 1, 0, {"marks", "marks-dropped", "tickets", "clamped"})])
def test_random_senders_keep_every_count_memory_and_step_within_bounds(seed, senders, limit,
                                                                       reaches):
    run = drive(seed, senders, 120 * SCALE, limit=limit)
    assert reaches <= run.reached, f"never reached: {sorted(reaches - run.reached)}"


def test_the_limits_it_holds_the_code_to_are_the_defaults():
    assert (Collector.names_limit, Collector.emitters_limit) == (NAMES_LIMIT, EMITTERS_LIMIT)
    assert (W.MESSAGE_WEIGHT_MAX, R.NOTICE_MAX, R.LINE_MAX) == (WEIGHT_MAX, NOTICE_MAX, 16 * MIB)


def test_marks_in_all_reach_their_limit_and_stay_there():
    """150 names tell 20 new ids a step, and every digest is confirmed: the marks of a name
    reach 200 and, with 150 names, all of them 20,000."""
    class Confirms(Collector):
        accepts, expects, tick_s = ("notice/*",), (), 600.0

        def deliver(self, digest):
            return self.confirmed(digest.ticket)

    wire, steady, wall, rng = Wire(), 0.0, T0, random.Random(8)
    c = Confirms(wire, store=MemoryStore())
    c.start(worker=False)
    most = 0
    for step in range(70):
        for n in range(150):
            wire.send(f"notice/a{n}/mail", {
                "v": 1, "emitter": "mail", "instance": utc(T0) + "-00000001", "audience": f"a{n}",
                "kind": "mail", "period_s": 30, "status": "ok", "as_of": utc(wall),
                "fragment": "", "total": 21, "items": [
                    {"id": f"i{step:03d}-{j:02d}", "when": "now", "since": utc(wall), "text": ""}
                    for j in range(20)]})
        steady, wall = steady + 1.0, wall + timedelta(seconds=1)
        found = c.step(steady, wall) and count_problems(c)
        assert not found, f"step {step}: {found}"
        most = max(most, sum(len(entry[1]) for entry in c._marks._names.values()))
    assert most == MARKS_ALL, f"the marks reached {most}, not {MARKS_ALL}"


def test_random_senders_against_a_watchdog_too():
    run = drive(5, 48, 80 * SCALE, Watchdog)
    assert {"names", "clamped", "inbox-dropped"} <= run.reached


# --------------------------------------------------------------------------- #
# The writer queue of a plug-in, filled by the host bus while the plug-in reads slowly
# --------------------------------------------------------------------------- #
def slow_reader(sock: socket.socket, rng: random.Random, over: threading.Event) -> None:
    sock.settimeout(0.05)
    while not over.is_set():
        try:
            if not sock.recv(rng.choice((1, 512, 65536))):
                return
        except (TimeoutError, OSError):
            continue
        if rng.random() < 0.3:
            over.wait(rng.choice((0.001, 0.005, 0.05)))


LINE_MAX_USED = 100_001                        # the longest line that the traffic below puts


def queue_problems(writer, limit: int, byte_limit: int) -> list:
    waits = list(writer._waits)
    names = Counter(one[0] for one in waits if one[0] is not None)
    out = []
    if writer._bytes != sum(len(one[1]) for one in waits):
        out.append("the byte count is not that of the lines that wait")
    if len(waits) > 2 * limit + 1:
        out.append(f"{len(waits)} wait, above twice its limit of {limit} and one STATE")
    if writer._bytes > 2 * byte_limit + LINE_MAX_USED:
        out.append(f"{writer._bytes} bytes wait, above twice {byte_limit} and one line")
    if len(waits) > limit and max(names.values(), default=0) > 1:
        out.append(f"a queue past its limit holds one name twice: {names.most_common(1)}")
    return out


def traffic(writer, rng: random.Random, batches: int, limit: int, byte_limit: int) -> None:
    """Puts 1,000 STATEs and EVENTs a batch, of 10 B to 100 kB: the size of a STATE is that of
    its name, so that a STATE replaced by a newer one does not grow."""
    sizes = (10, 100, 5000, 100_000)
    for batch in range(batches):
        began = time.monotonic()
        for _ in range(1000):
            name = rng.choice((None, f"s/{rng.randrange(300)}", f"s/{rng.randrange(5)}",
                               f"s/{rng.randrange(10 ** 9)}"))
            size = rng.choice(sizes) if name is None else sizes[zlib.crc32(name.encode()) % 4]
            writer.put(name, b"x" * size + b"\n")
        took = time.monotonic() - began
        with writer._ready:                      # the writer thread takes lines out meanwhile
            found = queue_problems(writer, limit, byte_limit)
        found += [f"1,000 puts took {took:.2f} s"] if took > PUTS_S_MAX else []
        assert not found, f"batch {batch}: {found}"


def test_random_traffic_into_a_writer_that_reads_slowly():
    rng, limit, over = random.Random(6), 2000, threading.Event()
    host_end, child_end = socket.socketpair()
    writer = R._Writer(host_end, [], limit, 300.0, lambda reason: None)
    writer.byte_limit = 4 * MIB
    reader = threading.Thread(target=slow_reader, args=(child_end, rng, over), daemon=True)
    writer.start()
    reader.start()
    try:
        traffic(writer, rng, 30 * SCALE, limit, 4 * MIB)
        assert writer.replaced and writer.dropped, "the queue was never full: nothing was tried"
    finally:
        over.set()
        writer.close()
        writer.join(2)
        host_end.close()
        child_end.close()


# --------------------------------------------------------------------------- #
# The host runner with a real child that sends what it likes
# --------------------------------------------------------------------------- #
ESCAPES = 44_000                              # of six bytes each: a line over NOTICE_MAX


def too_big_notice(kind: str) -> bytes:
    """A notice of a declared kind that is right in all but its line: over 256 KiB, made of
    escapes (``\\u0041``: six bytes, one character) so that it weighs far less than the budget
    of a message and only the limit of the line can refuse it. Its unknown field ``pad`` is
    ``ESCAPES`` characters long: seen on the bus, it got past the limit of the line."""
    line = raw_line(f"notice/agent-a/{kind}", "STATE", {**notice("agent-a", kind), "pad": "@"})
    line = line.replace(b'"pad": "@"', b'"pad": "' + b"\\u0041" * ESCAPES + b'"')
    assert len(line) > NOTICE_MAX
    return line


def hostile_lines(rng: random.Random, senders: list, wall: datetime,
                  kinds: "list | None" = None) -> list:
    lines = []
    for sender in senders:
        for name, value in sender.sends(0, wall)[:40]:
            lines.append(raw_line(name, "STATE", value))
    lines.insert(0, raw_line("x/" + "n" * 59_990, "EVENT", {"a": 1}))    # over the cut, under the weight
    pick = rng.random()
    if pick < 0.3:
        lines.append(b'{"_ctl": "degraded", "reason": "' + b"r" * 1_000_000 + b'"}\n')
    elif pick < 0.6:
        lines.append(raw_line("x/" + "n" * 50_000 + str(rng.random()), "EVENT", {"a": 1}))
    lines.append(raw_line(f"notice/{'q' * 300}/mail", "STATE", {"pad": "x" * 300_000}))
    lines += [raw_line(f"x/{rng.random()}", "EVENT", {"a": 1}) for _ in range(120)]   # many names
    return lines + [too_big_notice(kinds[0])] if kinds else lines


def host_problems(plugin, c) -> list:
    out = []
    if max((len(one) for one in plugin._audiences.values()), default=0) > AUDIENCES_PER_KIND:
        out.append("a kind reached more audiences than its limit")
    if len(plugin.refused_frames) > KEPT or len(plugin._log._lines) > KEPT:
        out.append("refused names or log lines above their limit")
    if any(len(one) > NAME_SHOWN + len(":STATE") for one in plugin.refused_frames):
        out.append("a refused name kept without its cut")
    if len(plugin.status) > STATUS_MAX:
        out.append(f"a status of {len(plugin.status)} characters")
    return out + count_problems(c) + numbers_problems(c)


def host_run(bench, **plugin) -> None:  # noqa: F811
    """A real child through the host, with what it sends to the Collector on the host's bus.
    *plugin*: arguments of the plug-in that a planted fault changes."""
    rng = random.Random(7)
    kinds = sorted(set(KINDS[:6]) - {"watch"})
    c = receiver(Collector, rng)(bench.bus, store=MemoryStore())
    c.start(worker=False)
    big = []                                     # the notices of a line over NOTICE_MAX that
    bench.bus.on_message(lambda msg: big.append(len(msg.value["pad"])) if (   # reached the bus
        R.is_notice(msg.namespace) and msg.type is MessageType.STATE
        and isinstance(msg.value, dict) and len(msg.value.get("pad", "")) == ESCAPES) else None)
    steady, wall = 0.0, T0
    for run in range(2):
        plugin_ = bench.running(notice_publishes=kinds, **plugin)
        senders = [Sender(rng, n, wall) for n in range(8)]
        for sender in senders:
            sender.kind = rng.choice(kinds)
        for round_ in range(6 * SCALE):
            bench.do(raw=hostile_lines(rng, senders, wall, kinds))
            steady, wall = steady + 1.0, wall + timedelta(seconds=1)
            began = time.monotonic()
            c.step(steady, wall)
            took = time.monotonic() - began
            c.answer_later()
            found = host_problems(plugin_, c)
            found += [f"step {took:.2f} s"] if took > STEP_S_MAX else []
            found += [f"{len(big)} notices of a line over {NOTICE_MAX} bytes reached the host bus"
                      ] if big else []
            assert not found, f"run {run}, round {round_}: {found}"
        assert plugin_.counts()["publishes_refused"] and plugin_.status.startswith("degraded(rrr")
        plugin_.stop()
    c.stop()
    assert c.counts()["accepted"] and c.counts()["clamped"], c.counts()


def test_random_hostile_child_through_the_host(bench):  # noqa: F811
    host_run(bench)


# --------------------------------------------------------------------------- #
# The peak of each hear and step, with the largest fields of every kind
# --------------------------------------------------------------------------- #
class Traced:
    """``tracemalloc`` round single calls: the peak that each call took above what was held
    before it (``worst``), and what is held now above what was held at the start (``held``)."""

    def __enter__(self):
        tracemalloc.start()
        self.base, self.worst, self.held = tracemalloc.get_traced_memory()[0], 0, 0
        return self

    def __exit__(self, *_):
        tracemalloc.stop()

    def call(self, function, *args):
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        out = function(*args)
        now, peak = tracemalloc.get_traced_memory()
        self.worst, self.held = max(self.worst, peak - before), now - self.base
        return out


@pytest.fixture
def work(monkeypatch):
    """The longest text that a check or a parse of a frame is given, written to ``seen[0]``: the
    work done in reading a frame is that of its fields, not of the frame."""
    seen = [0]
    matches, read_text = F.matches, F._read_text

    def spy_matches(pattern, value):
        seen[0] = max(seen[0], len(value) if isinstance(value, str) else 0)
        return matches(pattern, value)

    def spy_read_text(value, most, field):
        seen[0] = max(seen[0], len(value) if isinstance(value, str) else 0)
        return read_text(value, most, field)

    monkeypatch.setattr(F, "matches", spy_matches)
    monkeypatch.setattr(F, "_read_text", spy_read_text)
    return seen


def largest_frame(n: int, wall: datetime) -> tuple:
    """``(name, frame)`` of a right frame of which every text is at its limit."""
    audience = f"{n:04d}".ljust(LIMITS["audience"], "a")
    items = [{"id": f"{j:02d}".ljust(LIMITS["id"], "i"), "when": "ride",
              "text": "t" * LIMITS["text"], "since": utc(wall)} for j in range(20)]
    value = {"v": 1, "emitter": "e" * LIMITS["emitter"], "instance": utc(wall) + "-0123abcd",
             "audience": audience, "kind": "k" * LIMITS["kind"], "period_s": 30,
             "status": "ok", "as_of": utc(wall), "fragment": "f" * LIMITS["fragment"],
             "items": items, "total": 20}
    return f"notice/{audience}/{value['kind']}", value


def every_kind(names: int, bad: int, wall: datetime):
    """For each of *names*, a frame with every text at its limit, then *bad* frames that are
    wrong in one text each: over its limit by one or by a quarter of a MiB, a frame over 256 KiB
    for its unknown field, a name of a MiB. Made one at a time: the sender's memory is not
    the Collector's."""
    fields = [*LIMITS, "pad", "name", "items"]
    for n in range(names):
        name, value = largest_frame(n, wall)
        yield name, value, True
        for k in range(bad):
            field = fields[(n * bad + k) % len(fields)]
            if field == "name":
                yield "notice/" + "n" * (1 << 20), value, False
                continue
            size = {"pad": 300_000, "items": 21}.get(field) or (
                250_000, LIMITS[field] + 1)[(n + k) % 2]
            yield name, too_long(value, field, size), False


def test_each_hear_and_step_peaks_low_with_the_largest_fields_of_every_kind(work):
    """4,000 frames that are wrong in one text each, and 1,000 that are right and as large as a
    frame may be: the peak of every single hear and of the step, and what waits before the step."""
    rng = random.Random(21)
    wire = Wire()
    c = receiver(Collector, rng)(wire, store=MemoryStore())
    c.start(worker=False)
    wrong = right = 0
    with Traced() as traced:
        for name, value, is_right in every_kind(1000, 4, T0):
            traced.call(wire.send, name, value)
            right, wrong = right + is_right, wrong + (not is_right)
            assert traced.worst < HEAR_PEAK_MAX, f"a hear took {traced.worst / MIB:.1f} MiB"
        waiting = traced.held
        began = time.monotonic()
        traced.worst = 0
        traced.call(c.step, 1.0, T0)
        took = time.monotonic() - began
    counts = c.counts()
    assert (counts["accepted"], counts["bad-frame"]) == (right, wrong), counts
    assert waiting < HELD_MAX, f"{waiting / MIB:.0f} MiB wait for a step"
    assert traced.worst < STEP_PEAK_MAX and took < STEP_S_MAX, (traced.worst / MIB, took)
    assert work[0] <= WORK_CHARS_MAX, f"a check or a parse was given {work[0]} characters"


def squat(wire, c, count: int, wall: datetime, steady: float) -> float:
    """*count* emitters, one ride item each, one frame each; gives the steady time."""
    for n in range(count):
        wire.send(f"notice/a{n}/junk", {
            "v": 1, "emitter": f"sq{n}", "instance": utc(wall) + f"-{n:08x}", "audience": f"a{n}",
            "kind": "junk", "period_s": 30, "status": "ok", "as_of": utc(wall), "fragment": "",
            "items": [{"id": "x", "when": "ride", "text": "", "since": utc(wall)}], "total": 1})
        if n % 4 == 3:
            steady += 1.0
            c.step(steady, wall)
    return steady + 1.0


def test_the_squat_of_emitters_that_hold_an_item_and_fall_silent_ends():
    """The review's probe squat.py: 1,000 emitters, one item each, silent for a day and for a
    year; an honest emitter that comes after is taken, and nothing is held that is silent past
    its time. Each step's peak is measured."""
    rng = random.Random(22)
    wire = Wire()
    c = receiver(Collector, rng)(wire, store=MemoryStore())
    c.expects = ()
    c.start(worker=False)
    steady, wall, found = 0.0, T0, []
    with Traced() as traced:
        steady = squat(wire, c, 1000, wall, steady)
        for label, jump in (("day", 86400.0), ("year", 365 * 86400.0)):
            steady, wall = steady + jump, wall + timedelta(seconds=jump)
            for _ in range(6):                   # steps 2,400 s apart: 14,400 s
                steady, wall = steady + 2400.0, wall + timedelta(seconds=2400.0)
                traced.call(c.step, steady, wall)
            wire.send("notice/operator/disk", {
                "v": 1, "emitter": f"honest-{label}", "instance": utc(wall) + "-00000001",
                "audience": "operator", "kind": "disk", "period_s": 30, "status": "ok",
                "as_of": utc(wall), "fragment": "", "items": [], "total": 0})
            steady, wall = steady + 1.0, wall + timedelta(seconds=1)
            traced.call(c.step, steady, wall)
            if f"honest-{label}" not in c._last:
                found.append(f"after a {label} of silence the honest emitter is refused: "
                             f"{c.counts()['too-many-emitters']} times")
    assert not found, found
    assert c.counts()["emitters-evicted"] >= 1 and traced.worst < STEP_PEAK_MAX


def test_the_reviewers_three_senders_stay_within_their_bounds():
    """The senders of the fourth review that the generator could not make: bad frames with an
    ``instance`` of 250 KiB (4 a name, 1,000 names), names of a MiB (1,000), and 1,000 names of
    one audience with 20 ``now`` items each and a receiver that never answers."""
    def giant(step, wall):
        for i in range(1000):
            for j in range(4):
                yield f"notice/g{i}/mail", {"v": 1, "instance": "x" * (250 * 1024) + str(j)}

    def long_name(step, wall):
        for i in range(1000):
            yield f"notice/{'n' * (1 << 20)}{i}/mail", {"v": 1}

    def one_audience(step, wall):
        for i in range(1000):
            kind = f"k{i}"
            items = [{"id": f"i{step:03d}-{j:02d}", "when": "now", "since": utc(wall), "text": ""}
                     for j in range(20)]
            yield f"notice/one/{kind}", {
                "v": 1, "emitter": f"e{i % 900}", "instance": utc(wall) + "-0123abcd",
                "audience": "one", "kind": kind, "period_s": 30, "status": "ok",
                "as_of": utc(wall), "fragment": "", "items": items, "total": 20}

    for senders in (giant, long_name, one_audience):
        peaks_of(senders)


def peaks_of(senders) -> None:
    """Three steps of *senders* into a Collector: each hear's peak, what waits, each step."""
    rng, wire = random.Random(23), Wire()
    c = receiver(Collector, rng)(wire, store=MemoryStore())
    c.start(worker=False)
    with Traced() as traced:
        for step in range(3):
            traced.worst = 0
            for name, value in senders(step, T0):
                traced.call(wire.send, name, value)
                assert traced.worst < HEAR_PEAK_MAX, f"{senders.__name__}: {traced.worst}"
            assert traced.held < HELD_MAX, f"{senders.__name__}: {traced.held / MIB:.0f} MiB"
            began = time.monotonic()
            traced.worst = 0
            traced.call(c.step, float(step + 1), T0)
            assert time.monotonic() - began < STEP_S_MAX, senders.__name__
            assert traced.worst < STEP_PEAK_MAX, senders.__name__


def test_the_error_output_read_at_the_end_of_a_child_is_cut():
    """A child that wrote 1 MB to its error output and ended: what the host reads of it, at the
    peak, is a few tens of kB, not the size of the limit."""
    code = "import sys; sys.stderr.write('e' * 1_000_000); sys.stderr.flush()"
    proc = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE)
    try:
        time.sleep(0.5)                  # it writes until the pipe is full
        with Traced() as traced:
            words = traced.call(R.last_words, proc.stderr)
        assert 0 < len(words) <= LAST_WORDS_MAX, len(words)
        assert traced.worst < 4 * LAST_WORDS_MAX, f"the read took {traced.worst / MIB:.1f} MiB"
    finally:
        proc.kill()
        proc.wait(timeout=10)
        proc.stderr.close()


# --------------------------------------------------------------------------- #
# One budget, in the unit that memory is paid in: the decoded weight of a message
# --------------------------------------------------------------------------- #
#: the elements of a list that make a message just under the budget (65,453 of 65,536 for the
#: first two, 65,501 for floats, 65,519 for texts), as the measure of the code says and the
#: instrument does not
AT_BUDGET = {"{}": (b"{}", 612), "[]": (b"[]", 612), "floats": (b"1.5", 1327),
             "strings": (b'"ab"', 777)}
#: as many nodes as the count of the first check lets by (under 65,536 with the rest of the line)
UNDER_COUNT = {"{}": 32_000, "[]": 32_000, "floats": 40_000, "strings": 15_000}
MESSAGE_OVERHEAD = 4096                       # a message of the bus around its value
BUS_NAMES = 64 + 1                            # the names that the fill makes, and their last
FILL = BUS_LOG + 40                           # the messages of the fill: more than the log holds
BATCH = 10                                    # the hostile lines of one round
HOSTILE_PEAK_MAX = 16 * MIB                   # a round: ten lines of 256 KiB, a parse of 3 MiB
LINE_PEAK_MAX = 6 * R.LINE_MAX                # a line of 16 MiB, read and not parsed
HOSTILE_PER_NAME = 40                         # lines of 256 KiB of each shape for each name set


Ctx = namedtuple("Ctx", "bench held plugin bound")      # what each part of the weight run needs


def listed(item: bytes, count: int) -> bytes:
    return b"[" + b",".join([item] * count) + b"]"


def message_line(name: str, value: bytes, typ: str = "STATE") -> bytes:
    """A line of *typ* whose value is *value*; an EVENT's data is an object, so there it is the
    one field ``v``."""
    key = b'"val": ' if typ == "STATE" else b'"data": '
    head = raw_line(name, typ, 0).replace(key + b"0", key)
    return head[:-2] + (value if typ == "STATE" else b'{"v": ' + value + b"}") + b"}\n"


def shape_line(shape: str, name: str, nodes: int = 0, size: int = 0) -> bytes:
    """A line for *name* whose value is a list of *shape*: *nodes* of them, or as many as fit
    in a line of at most *size* bytes."""
    item = AT_BUDGET[shape][0]
    if size:
        nodes = (size - len(message_line(name, b"[]")) - 2) // (len(item) + 1)
    return message_line(name, listed(item, nodes))


def over_by_count(line: bytes) -> bool:
    """Whether the count of four bytes alone puts *line* over the budget (written here, not
    read from the code)."""
    return sum(line.count(one) for one in (b"[", b"{", b",", b":")) > WEIGHT_MAX


@contextlib.contextmanager
def settled_heap():
    """What a full collection costs is what the process holds, and in this folder's run that is
    the whole session: every test collected and every module of them imported (285,000 objects
    at 5,100 tests: 25 ms a call). ``Held.now`` and ``decoded_memory`` collect before each
    reading, about 1,600 times in one ``weight_run``, and test_bounds_faults.py makes that run
    again for each fault of the weight: 41 of the 59 seconds of one fault, 568 seconds in all
    (the first 1% of the CI log; 21 faults). The objects that are there when the run starts
    are not what it measures (tracemalloc follows only what is made after it starts), so they
    are set out of the collector's sight for the run (``gc.freeze``) and a collection costs what
    the run itself holds (about 3 ms). They are back after it, also when an assertion ends it."""
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()


def on_a_settled_heap(func):
    @functools.wraps(func)
    def run(*args, **kwargs):
        with settled_heap():
            return func(*args, **kwargs)
    return run


class Held:
    """What the host process holds above its start (``tracemalloc``), and the peak of one round."""

    def __enter__(self):
        gc.collect()
        tracemalloc.start()
        self.base = tracemalloc.get_traced_memory()[0]
        return self

    def now(self) -> int:
        gc.collect()
        return tracemalloc.get_traced_memory()[0] - self.base

    def round(self, bench, lines) -> "tuple[int, int]":
        """Send *lines* in one round; ``(the peak above what was held before, what is held now)``."""
        before = self.now()
        tracemalloc.reset_peak()
        bench.do(raw=lines)
        peak = tracemalloc.get_traced_memory()[1] - self.base - before
        bench.heard.clear()                      # the harness keeps its own reference
        return peak, self.now()

    def __exit__(self, *_):
        tracemalloc.stop()


def fill_the_log(ctx: Ctx) -> int:
    """Right messages at the budget, on 64 names, until the log of the bus is full and past
    it. What it holds then is within the arithmetic bound; a bus that keeps nothing would
    prove nothing. Returns what is held."""
    bench, held, plugin_, bound = ctx
    shapes, refused = list(AT_BUDGET), plugin_.counts()["publishes_refused"]
    for start in range(0, FILL, 50):
        held.round(bench, [message_line(f"notice/a{n % 64}/mail", listed(*AT_BUDGET[shapes[n % 4]]))
                           for n in range(start, min(start + 50, FILL))])
    full = held.now()
    assert plugin_.counts()["publishes_refused"] == refused, plugin_.heavy
    assert len(bench.bus._message_log) == BUS_LOG, len(bench.bus._message_log)
    assert full > BUS_LOG * 32 * 1024, f"a full bus log holds only {full / MIB:.0f} MiB"
    assert full < bound, f"{full / MIB:.0f} MiB held: more than {bound / MIB:.0f} MiB"
    return full


def hostile_round(ctx: Ctx, shape: str, names: int, first: int, expected: dict) -> int:
    """Ten lines of one shape: five of 256 KiB, and five with as many nodes as the count of the
    first check lets by. Each is refused at the stage that the arithmetic gives, and the round
    takes little at its peak. Returns what is held."""
    bench, held, plugin_, bound = ctx
    name = lambda k: f"notice/a{(first + k) % names}/mail"          # noqa: E731
    lines = [shape_line(shape, name(k), size=NOTICE_MAX) for k in range(BATCH // 2)]
    lines += [shape_line(shape, name(k), nodes=UNDER_COUNT[shape]) for k in range(BATCH // 2)]
    for line in lines:
        expected["prescan" if over_by_count(line) else "exact"] += 1
    peak, now = held.round(bench, lines)
    assert plugin_.heavy == expected, (shape, names, plugin_.heavy, expected)
    assert peak < HOSTILE_PEAK_MAX, f"{shape}: a round took {peak / MIB:.0f} MiB"
    return now


#: lines whose count of four bytes is over the budget's by less than a factor of two, so that
#: each of the four bytes is needed to put it over (without one of them the count is under, and
#: the exact weight refuses the line instead of the first check)
JUST_OVER_THE_COUNT = {
    "[]": lambda: message_line("notice/a0/mail", listed(b"[]", 40_000)),
    "{}": lambda: message_line("notice/a0/mail", listed(b"{}", 40_000)),
    "floats": lambda: message_line("notice/a0/mail", listed(b"1.5", 70_000)),
    "pairs": lambda: message_line("notice/a0/mail", b"{" + b",".join(
        b'"k%d":0' % n for n in range(40_000)) + b"}"),
}


def just_over_the_count(ctx: Ctx, expected: dict) -> None:
    """One line of each shape of ``JUST_OVER_THE_COUNT``, twice: each is refused at the stage that
    the instrument's own count gives (the first check, for all of them)."""
    bench, held, plugin_, bound = ctx
    for name, make in JUST_OVER_THE_COUNT.items():
        line = make()
        assert over_by_count(line) and sum(line.count(one) for one in (b"[", b"{", b",", b":")
                                           ) < 2 * WEIGHT_MAX, name
        expected["prescan"] += 2
        peak, now = held.round(bench, [line, line])
        assert plugin_.heavy == expected, (name, plugin_.heavy, expected)
        assert peak < HOSTILE_PEAK_MAX, f"{name}: a round took {peak / MIB:.0f} MiB"


def hostile_lines_of_the_review(ctx: Ctx) -> int:
    """256 KiB lines of every shape on one name and on 64, and the same just under the count:
    refused, and nothing more held. Returns what is held."""
    bench, held, plugin_, bound = ctx
    expected = dict(plugin_.heavy)
    before = dict(expected)
    for shape in AT_BUDGET:
        for names in (1, 64):
            for first in range(0, HOSTILE_PER_NAME, BATCH):
                now = hostile_round(ctx, shape, names, first, expected)
                assert now < bound, f"{shape}: {now / MIB:.0f} MiB held after a round"
    assert expected["prescan"] > before["prescan"] and expected["exact"] > before["exact"], expected
    just_over_the_count(ctx, expected)
    return held.now()


def line_of_16_mib(ctx: Ctx) -> "tuple[int, int]":
    """16 MiB of ``[]``: read, counted, refused, never parsed. ``(its peak, what is held after)``."""
    bench, held, plugin_, bound = ctx
    line = message_line("notice/a0/mail", listed(b"[]", (R.LINE_MAX - 200) // 3))
    assert len(line) <= R.LINE_MAX and over_by_count(line)
    before = plugin_.heavy["prescan"]
    peak, _ = held.round(bench, [line])
    del line
    now = held.now()
    assert plugin_.heavy["prescan"] == before + 1, plugin_.heavy
    assert peak < LINE_PEAK_MAX, f"a line of {R.LINE_MAX >> 20} MiB took {peak / MIB:.0f} MiB"
    assert now < bound, f"{now / MIB:.0f} MiB held after the line of 16 MiB"
    return peak, now


# --------------------------------------------------------------------------- #
# The shapes of the reviews, each sized two ways: by the code's own weight and by what the parse
# really holds. A weight that stops counting something is seen at one of the two.
# --------------------------------------------------------------------------- #
def _items(make, count: int) -> bytes:
    return b"[" + b",".join(make(n) for n in range(count)) + b"]"


#: name -> a value of that shape made of n parts, held in more memory the bigger n is
REVIEW_SHAPES = {
    "{}": lambda n: listed(b"{}", n), "[]": lambda n: listed(b"[]", n),
    "floats": lambda n: listed(b"1.5", n), "texts": lambda n: listed(b'"ab"', n),
    "1-char astral texts": lambda n: listed('"\U0001f600"'.encode(), n),
    "1-char euro texts": lambda n: listed('"€"'.encode(), n),
    "2-char euro texts": lambda n: _items(lambda k: ('"€%c"' % chr(0x20ac + k % 50)).encode(), n),
    "32-digit ints": lambda n: _items(lambda k: b"%d" % (10 ** 31 + k), n),
    "dicts of one unique key": lambda n: _items(lambda k: b'{"k%d":1000}' % k, n),
    "one dict, unique keys of 40 characters": lambda n: b"{" + b",".join(
        b'"' + b"k" * (39 - len(b"%d" % k)) + b"%d" % k + b'":1' for k in range(n)) + b"}",
    "one dict, keys of 30,000 characters": lambda n: b"{" + b",".join(
        b'"%05d' % k + b"k" * 29_995 + b'":1' for k in range(n)) + b"}",
    "one text of astral characters": lambda n: b'"' + "\U0001f600".encode() * (n * 100) + b'"',
    "one ASCII text": lambda n: b'"' + b"x" * (n * 100) + b'"',
    "nested lists": lambda n: b"[" * n + b"]" * n,
}
SHAPES_PER_KIND = 30                          # messages of each shape at the budget, for each kind: 26 x 30 are under the log's 1,000
SHAPES_OVER = 1.3                             # what the parse holds of a line that must be refused
KINDS_SENT = {"STATE": "notice/a%d/mail", "EVENT": "plugins/printer/pong"}


def decoded_memory(line: bytes) -> int:
    """What ``json.loads`` of *line* holds (``tracemalloc``), measured here, not by the weight."""
    gc.collect()
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        try:
            value = json.loads(line)              # noqa: F841 - held until it is measured
        except RecursionError:
            return 1 << 60                        # too deep to parse: over any budget
        gc.collect()
        return tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()


def weighs_within(line: bytes) -> bool:
    """Whether the code's weight of *line* decoded is within the budget (and the line is one that
    the host reads); a line too deep for the parser is not."""
    try:
        return not W.is_too_heavy(json.loads(line)) and len(line) < R.LINE_MAX
    except RecursionError:
        return False


def biggest_n(fits) -> int:
    """The biggest n >= 1 for which ``fits(n)`` holds, fits being true for small n and false
    after some n (doubling, then halving)."""
    low = 1
    while low < 1 << 22 and fits(low * 2):
        low *= 2
    high = low * 2
    while high - low > 1:
        mid = (low + high) // 2
        low, high = (mid, high) if fits(mid) else (low, mid)
    return low


def shape_lines(kind: str, shape: str) -> "tuple[bytes, bytes]":
    """``(a line of this shape that the code's weight puts just under the budget, a line that
    the parse really holds SHAPES_OVER times the budget in)``; both a message of *kind*."""
    make, ns = REVIEW_SHAPES[shape], KINDS_SENT[kind] % 0 if kind == "STATE" else KINDS_SENT[kind]
    line = lambda n: message_line(ns, make(n), kind)                            # noqa: E731
    under = biggest_n(lambda n: weighs_within(line(n)))
    over = biggest_n(lambda n: decoded_memory(make(n)) < SHAPES_OVER * WEIGHT_MAX
                   and len(line(n)) < R.LINE_MAX // 2)
    return line(under), line(over + 1)


def shapes_run(ctx: Ctx, lines: dict) -> float:
    """With the lines of ``shape_lines`` (made before the measure starts): *SHAPES_PER_KIND*
    messages of each shape at the budget are taken, and what is held grows by at most the budget
    of a message each (the arithmetic of the log, one message at a time); a line that the parse
    holds more than the budget in is refused, whatever its shape, STATE or EVENT, and adds
    nothing to what is held. Returns the most that a message of any shape held, as a part of the
    budget."""
    bench, held, plugin_, bound = ctx
    worst = 0.0
    for (shape, kind), (under, over) in lines.items():
        before, refused = held.now(), plugin_.counts()["publishes_refused"]
        for start in range(0, SHAPES_PER_KIND, BATCH):
            held.round(bench, [under] * BATCH)
            now = held.now()
            assert now - before <= (start + BATCH) * (WEIGHT_MAX + MESSAGE_OVERHEAD), (
                f"{shape} as {kind}: {(now - before) / (start + BATCH):.0f} bytes held a message "
                f"of at most {WEIGHT_MAX} + {MESSAGE_OVERHEAD} (a line of {len(under)} bytes)")
        worst = max(worst, (held.now() - before) / (SHAPES_PER_KIND * WEIGHT_MAX))
        assert plugin_.counts()["publishes_refused"] == refused, (shape, kind, plugin_.heavy)
        before, refused = held.now(), plugin_.counts()["publishes_refused"]
        held.round(bench, [over] * BATCH)
        assert plugin_.counts()["publishes_refused"] == refused + BATCH, (
            f"{shape} as {kind}: a line of {len(over)} bytes that holds over "
            f"{SHAPES_OVER} x {WEIGHT_MAX} was not refused", plugin_.heavy)
        assert held.now() - before < MESSAGE_OVERHEAD, (shape, kind, held.now() - before)
    return worst


def line_of_big_ints(ctx: Ctx) -> int:
    """A line of 16 MiB, as the longest the contract takes, of integers of 4,300 digits (the
    most that Python parses): its count is 3,800, far under the budget's, so only the scan for a
    run of digits can stop it before a parse that holds the GIL for a quarter of a second.
    Returns its peak."""
    bench, held, plugin_, bound = ctx
    line = message_line("notice/a0/mail", b"[" + b",".join([b"9" * 4300] * 3800) + b"]")
    assert len(line) <= R.LINE_MAX and not over_by_count(line)
    before = dict(plugin_.heavy)
    peak, _ = held.round(bench, [line])
    del line
    assert plugin_.heavy == {"prescan": before["prescan"] + 1, "exact": before["exact"]}, (
        "a line of integers of 4,300 digits was parsed", plugin_.heavy)
    assert peak < LINE_PEAK_MAX, f"a line of big integers took {peak / MIB:.0f} MiB"
    return peak


def weight_run(bench, phases=("fill", "hostile", "line", "shapes"), **plugin) -> None:  # noqa: F811
    """A real child, and the host bus with its log at its real size. First the bus is FILLED
    with right messages at the budget: what it holds is within the arithmetic bound, log times
    budget. Then, with the log full, the child sends the shapes of the review: 256 KiB lines of
    ``{}``, ``[]`` and floats (and of texts) on one name and on 64, the same kept just under the
    count of the first check (so that the exact weight is the one to refuse them), and a line of
    16 MiB of ``[]``. Each must be refused, at the stage that the arithmetic gives, and add
    nothing to what is held. A cheap refusal is seen in the counts of the plug-in (``heavy``) and
    in the peak, not only in what is held after. The ``shapes`` phase comes first, with the log
    empty: 13 shapes of the reviews (short texts that are not ASCII, dicts of unique keys and of
    long keys, long texts, ints of 32 digits, nested lists) as a STATE and as an EVENT, each sized
    to the budget by the code's weight (what is held grows by at most the budget a message) and
    each sized to hold 1.3 x the budget by a parse measured here (refused, nothing held): a weight
    that stops counting something is seen at one of the two."""
    assert bench.bus._log_limit == BUS_LOG, "the instrument runs on the bus as it is"
    lines = {(shape, kind): shape_lines(kind, shape)       # made before the measure starts
             for shape in REVIEW_SHAPES for kind in KINDS_SENT} if "shapes" in phases else {}
    plugin_ = bench.running(notice_publishes=["mail"], **plugin)
    bound = (BUS_LOG + BUS_NAMES) * (WEIGHT_MAX + MESSAGE_OVERHEAD)
    report, worst = {}, 0.0
    with Held() as held:
        ctx = Ctx(bench, held, plugin_, bound)
        if "shapes" in phases:                   # first: with the log empty, what each message holds is seen
            worst = shapes_run(ctx, lines)
            report["after the shapes"] = held.now()
        if "fill" in phases:
            report["full"] = fill_the_log(ctx)
        if "hostile" in phases:
            report["after the hostile lines"] = hostile_lines_of_the_review(ctx)
            assert report["after the hostile lines"] < report.get("full", 0) + 8 * MIB, report
        if "line" in phases:
            report["peak of the 16 MiB line"], report["after it"] = line_of_16_mib(ctx)
            report["peak of the 16 MiB line of big ints"] = line_of_big_ints(ctx)
    assert plugin_.status == "running", plugin_.status
    assert plugin_.counts()["publishes_refused"] == sum(plugin_.heavy.values()), plugin_.heavy
    print(f"\nweight_run {phases}: bound {bound / MIB:.1f} MiB; " + ", ".join(
        f"{k} {v / MIB:.1f} MiB" for k, v in report.items()) + f"; refused {plugin_.heavy}"
        + (f"; most held by a message of a shape {worst:.2f} of the budget" if worst else ""))
    plugin_.stop()


weight_run = on_a_settled_heap(weight_run)   # every caller, the faults of test_bounds_faults.py too


def test_a_child_cannot_make_the_host_hold_more_than_the_budget_of_a_message_each(bench):  # noqa: F811
    weight_run(bench)
