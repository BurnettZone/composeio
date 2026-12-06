"""Shared helpers for the tests of ``compose_plugins.peers`` ([SPEC:PEER-NOTICES]).

Three instruments, none of which uses the code under test to judge it:

- ``frame``/``item`` build notice frames from [PEER-FRAME] alone; every frame that
  a Collector hears in these tests comes from here, never from an Emitter.
- ``problems``/``sent_problems`` check a frame against [PEER-FRAME], field by field.
  ``BROKEN`` is a table of frames that are wrong in one field each.
- ``Station`` drives an Emitter and ``Rig`` a Collector or Watchdog by the seams of
  [PEER-SEAM]: ``start(worker=False)``, then ``step(steady, wall)`` on a made-up clock.

``compose_plugins.peers`` is imported inside a test, never at module level, so each
test fails on its own while the package is missing.
"""
from __future__ import annotations

import copy
import importlib
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from composebus.bus import ComposeIOBus

T0 = datetime(2026, 12, 6, 18, 40, tzinfo=timezone.utc)
INSTANCE = "2026-12-06T17:03:22.123Z-9f2c01ab"
WHENS = ("now", "after", "ride")


def peers():
    """The package under test."""
    return importlib.import_module("compose_plugins.peers")


def ago(seconds: float) -> datetime:
    return T0 - timedelta(seconds=seconds)


def later(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def utc(moment: datetime) -> str:
    """A UTC text with three fraction digits and ``Z``."""
    moment = moment.astimezone(timezone.utc)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03d}Z"


# --------------------------------------------------------------------------- #
# Building frames, from [PEER-FRAME].
# --------------------------------------------------------------------------- #
def item(item_id: str, when: str = "now", since: datetime = T0, **more) -> dict:
    made = {"id": item_id, "since": utc(since), "when": when, "text": ""}
    if when == "after":
        made["after_s"] = 900
    return {**made, **more}


def _place(one: dict) -> tuple:
    return WHENS.index(one["when"]), one["since"], one["id"]


def frame(*items: dict, as_of: datetime = T0, **fields) -> dict:
    """A right frame with *items* in their order; *fields* replace what it would say."""
    kind = fields.get("kind", "mail")
    made = {
        "v": 1, "emitter": kind, "instance": INSTANCE, "audience": "agent-a", "kind": kind,
        "period_s": 30, "status": "ok", "as_of": utc(as_of),
        "fragment": f"{len(items)} {kind}" if items else "", "total": len(items),
        "items": sorted(items, key=_place),
    }
    return {**made, **fields}


def address(value: dict) -> str:
    return f"notice/{value['audience']}/{value['kind']}"


# --------------------------------------------------------------------------- #
# Checking frames, from [PEER-FRAME]. Each rule answers for one field.
# --------------------------------------------------------------------------- #
_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
_AUDIENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_WORD = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_RANDOM = re.compile(r"-[0-9a-f]{8}")
RESERVED = ("stamped_by", "request_id", "reply_to", "deadline")


def is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_utc(value) -> bool:
    if not isinstance(value, str) or not _UTC.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return False
    return True


def is_text(value, low: int, high: int) -> bool:
    return (isinstance(value, str) and low <= len(value) <= high
            and not any(unicodedata.category(c) == "Cc" for c in value))


def _matches(pattern: re.Pattern):
    return lambda value: isinstance(value, str) and bool(pattern.fullmatch(value))


def is_instance(value) -> bool:
    return (isinstance(value, str) and is_utc(value[:24])
            and bool(_RANDOM.fullmatch(value[24:])))


FRAME_RULES = {
    "v": lambda v: is_int(v) and v == 1,
    "emitter": _matches(_WORD),
    "instance": is_instance,
    "audience": _matches(_AUDIENCE),
    "kind": _matches(_WORD),
    "period_s": lambda v: is_number(v) and v > 0,
    "as_of": is_utc,
    "status": lambda v: v in ("ok", "unreadable", "stopping"),
    "fragment": lambda v: is_text(v, 0, 40),
    "total": is_int,
    "items": lambda v: isinstance(v, list) and len(v) <= 20,
}
ITEM_RULES = {
    "id": lambda v: is_text(v, 1, 128),
    "since": is_utc,
    "when": lambda v: v in WHENS,
    "text": lambda v: is_text(v, 0, 60),
}


def _by_rules(value: dict, rules: dict) -> list:
    return [name for name, right in rules.items()
            if name not in value or not right(value[name])]


def _item_problems(one) -> list:
    if not isinstance(one, dict):
        return ["items"]
    wrong = _by_rules(one, ITEM_RULES)
    has = "after_s" in one
    if has != (one.get("when") == "after"):
        wrong.append("after_s")
    elif has and not (is_number(one["after_s"]) and one["after_s"] >= 0):
        wrong.append("after_s")
    return wrong


def _together(name: str, value: dict) -> list:
    """The rules that hold between fields, once each field alone is right."""
    items = value["items"]
    wrong = []
    if name != address(value):
        wrong.append("address")
    if value["total"] < len(items):
        wrong.append("total")
    if len({one["id"] for one in items}) != len(items):
        wrong.append("id")
    if items != sorted(items, key=_place):
        wrong.append("order")
    if value["status"] != "ok" and (value["fragment"], value["total"], items) != ("", 0, []):
        wrong.append("not-ok")
    if "validity_s" in value and not (is_number(value["validity_s"])
                                      and value["validity_s"] >= 3 * value["period_s"]):
        wrong.append("validity_s")
    return wrong


def problems(name: str, value) -> list:
    """What is wrong with a frame under *name*, as field names; empty when it is right."""
    if not isinstance(value, dict):
        return ["frame"]
    wrong = _by_rules(value, FRAME_RULES)
    if "items" not in wrong:
        wrong += [found for one in value["items"] for found in _item_problems(one)]
    return wrong or _together(name, value)


def sent_problems(name: str, value) -> list:
    """``problems``, and no class may send a reserved field."""
    return problems(name, value) + [field for field in RESERVED if field in value]


# --------------------------------------------------------------------------- #
# Frames that are wrong in one field: label -> (the field, the change).
# --------------------------------------------------------------------------- #
def sample() -> dict:
    """A right frame with a ``now`` and an ``after`` item."""
    return frame(item("n1", text="Disk full"), item("a1", "after", ago(600)))


def _put(field: str, value):
    return lambda made: made.update({field: value})


def _put_item(index: int, field: str, value):
    return lambda made: made["items"][index].update({field: value})


def _drop(field: str):
    return lambda made: made.pop(field)


def _drop_item(index: int, field: str):
    return lambda made: made["items"][index].pop(field)


def _many(count: int):
    return lambda made: made.update(items=[item(f"m{i:02d}") for i in range(count)], total=count)


BROKEN = {
    **{f"no-{name}": (name, _drop(name)) for name in FRAME_RULES},
    **{f"item-no-{name}": (name, _drop_item(0, name)) for name in ITEM_RULES},
    "v-0": ("v", _put("v", 0)),
    "v-bool": ("v", _put("v", True)),
    "v-text": ("v", _put("v", "1")),
    "emitter-capital": ("emitter", _put("emitter", "Mail")),
    "emitter-33": ("emitter", _put("emitter", "m" * 33)),
    "instance-no-random": ("instance", _put("instance", INSTANCE[:24])),
    "instance-no-fraction": ("instance", _put("instance", "2026-12-06T17:03:22Z-9f2c01ab")),
    "audience-other": ("address", _put("audience", "agent-b")),
    "kind-other": ("address", _put("kind", "dsd")),
    "period-0": ("period_s", _put("period_s", 0)),
    "period-bool": ("period_s", _put("period_s", True)),
    "period-nan": ("period_s", _put("period_s", math.nan)),
    "period-infinite": ("period_s", _put("period_s", math.inf)),
    "period-text": ("period_s", _put("period_s", "30")),
    "as-of-no-fraction": ("as_of", _put("as_of", "2026-12-06T18:40:00Z")),
    "as-of-offset": ("as_of", _put("as_of", "2026-12-06T18:40:00.000+00:00")),
    "as-of-six-digits": ("as_of", _put("as_of", "2026-12-06T18:40:00.000000Z")),
    "as-of-month-13": ("as_of", _put("as_of", "2026-13-06T18:40:00.000Z")),
    "as-of-number": ("as_of", _put("as_of", 1796582400)),
    "status-other": ("status", _put("status", "fine")),
    "fragment-41": ("fragment", _put("fragment", "x" * 41)),
    "fragment-control": ("fragment", _put("fragment", "2\nmail")),
    "fragment-none": ("fragment", _put("fragment", None)),
    "total-too-small": ("total", _put("total", 1)),
    "total-bool": ("total", _put("total", True)),
    "total-float": ("total", _put("total", 2.5)),
    "items-21": ("items", _many(21)),
    "items-object": ("items", _put("items", {})),
    "items-not-objects": ("items", _put("items", ["n1", "a1"])),
    "unreadable-with-items": ("not-ok", _put("status", "unreadable")),
    "stopping-with-items": ("not-ok", _put("status", "stopping")),
    "validity-short": ("validity_s", _put("validity_s", 89)),
    "validity-none": ("validity_s", _put("validity_s", None)),
    "item-id-empty": ("id", _put_item(0, "id", "")),
    "item-id-129": ("id", _put_item(0, "id", "x" * 129)),
    "item-id-number": ("id", _put_item(0, "id", 7)),
    "item-id-twice": ("id", _put_item(0, "id", "a1")),
    "item-since-no-fraction": ("since", _put_item(0, "since", "2026-12-06T18:39:50Z")),
    "item-when-other": ("when", _put_item(0, "when", "soon")),
    "item-text-61": ("text", _put_item(0, "text", "x" * 61)),
    "item-text-control": ("text", _put_item(0, "text", "Disk\x1bfull")),
    "item-after-no-age": ("after_s", _drop_item(1, "after_s")),
    "item-after-negative": ("after_s", _put_item(1, "after_s", -1)),
    "item-after-bool": ("after_s", _put_item(1, "after_s", True)),
    "item-now-with-age": ("after_s", _put_item(0, "after_s", 900)),
    "items-order": ("order", lambda made: made["items"].reverse()),
}


def broken(label: str) -> dict:
    made = sample()
    BROKEN[label][1](made)
    return made


# --------------------------------------------------------------------------- #
# The made-up clock, and the two drivers.
# --------------------------------------------------------------------------- #
class Clock:
    def __init__(self):
        self.steady, self.wall = 5000.0, T0

    def advance(self, seconds: float, wall: "float | None" = None) -> None:
        self.steady += seconds
        self.wall += timedelta(seconds=seconds if wall is None else wall)


class Sent(NamedTuple):
    """One message as it was when the bus carried it; ``live`` is the object itself."""

    name: str
    value: dict
    live: object
    staleness: "float | None"
    hold: "bool | None"
    engine: "str | None"


def record(bus) -> list:
    """Every STATE message that *bus* carries from now on."""
    heard = []

    def keep(message):
        if message.type.value != "state":
            return
        space = bus.get_namespace(message.namespace)
        heard.append(Sent(message.namespace, copy.deepcopy(message.value), message.value,
                          space and space.staleness_timeout, space and space.hold,
                          space and space.state_engine.engine_type))
    bus.on_message(keep)
    return heard


class Station:
    """An Emitter named ``mail`` whose audiences and readings a test sets.

    ``pending`` maps an audience to what ``snapshot`` gives: a State, or a function that
    makes one (or raises) inside ``snapshot``."""

    def __init__(self, pending: dict, **settings):
        api, station = peers(), self
        self.pending, self.clock, self.bus = pending, Clock(), ComposeIOBus()
        self.audiences = lambda: list(self.pending)
        self.sent = record(self.bus)

        class Source(api.Emitter):
            name = kind = "mail"

            def audiences(self):
                return station.audiences()

            def snapshot(self, audience):
                found = station.pending[audience]
                return found() if callable(found) else found

        for name, value in settings.items():
            setattr(Source, name, value)
        self.it = Source(self.bus)

    def start(self) -> "Station":
        self.it.start(worker=False)
        return self

    def step(self, seconds: float = 0, wall: "float | None" = None) -> list:
        """Advance, step, and give what was sent; each frame must be right."""
        self.clock.advance(seconds, wall)
        before = len(self.sent)
        self.count = self.it.step(self.clock.steady, self.clock.wall)
        return self.checked(before)

    def stop(self) -> list:
        before = len(self.sent)
        self.it.stop(self.clock.wall)
        return self.checked(before)

    def checked(self, before: int) -> list:
        new = self.sent[before:]
        assert [(one.name, sent_problems(one.name, one.value)) for one in new] == [
            (one.name, []) for one in new]
        return new


def by_audience(sent: list) -> dict:
    """audience -> frame, for one round; two frames for one audience are a fault."""
    made = {one.value["audience"]: one.value for one in sent}
    assert len(made) == len(sent), [one.name for one in sent]
    return made


class Rig:
    """A Collector (or, with ``base``, a Watchdog) on its own bus and a made-up clock.

    ``answer`` is what ``deliver`` does; a restart is ``restarted()``."""

    def __init__(self, store=None, clock: "Clock | None" = None, base: str = "Collector",
                 **settings):
        api, rig = peers(), self
        self.clock, self.bus = clock or Clock(), ComposeIOBus()
        self.store = api.MemoryStore() if store is None else store
        self.base, self.settings = base, {"accepts": ("notice/*",), **settings}
        self.offered, self.answer = [], lambda digest: True
        self.heard = record(self.bus) if base == "Watchdog" else []

        class Listener(getattr(api, base)):
            def deliver(self, digest):
                rig.offered.append(digest)
                return rig.answer(digest)

        for name, value in self.settings.items():
            setattr(Listener, name, value)
        self.it = Listener(self.bus, store=self.store)
        self.it.start(worker=False)
        self.step(0)

    def restarted(self, store=None) -> "Rig":
        """A new one on a new bus, with the same store, settings and clock."""
        return Rig(self.store if store is None else store, self.clock, self.base, **self.settings)

    # -- the source's side --
    def feed(self, value, name: "str | None" = None) -> None:
        self.bus.publish_state(name or address(value), copy.deepcopy(value))

    def send(self, *items: dict, **fields) -> None:
        """Feed a right frame made now."""
        self.feed(frame(*items, as_of=self.clock.wall, **fields))

    # -- time --
    def step(self, seconds: float = 1, wall: "float | None" = None) -> list:
        """Advance and step once; gives the digests that this step offered."""
        self.clock.advance(seconds, wall)
        before = len(self.offered)
        self.it.step(self.clock.steady, self.clock.wall)
        return self.offered[before:]

    def at(self, wall: datetime) -> list:
        """One step a second later, with the wall clock at *wall* (as after a sleep)."""
        return self.step(1, (wall - self.clock.wall).total_seconds())

    def walk(self, seconds: int, each=None) -> list:
        """Step once a second, so the Collector is never away; *each* runs before a step."""
        before = len(self.offered)
        for _ in range(seconds):
            if each is not None:
                each()
            self.step(1)
        return self.offered[before:]

    def tell(self, seconds: float = 1) -> list:
        """Step once and confirm what it offers."""
        new = self.step(seconds)
        assert [self.it.confirmed(digest.ticket) for digest in new] == [True] * len(new)
        return new

    # -- what it knows --
    def state(self, emitter: str = "mail") -> str:
        return self.it.view("agent-a").conditions[emitter].state

    def held(self, audience: str = "agent-a") -> dict:
        return ids(self.it.view(audience))

    def part(self, kind: str = "mail", audience: str = "agent-a"):
        return {part.kind: part for part in self.it.view(audience).parts}[kind]

    def count(self, name: str) -> int:
        return self.it.counts().get(name, 0)


def ids(view) -> dict:
    """kind -> the ids of its items, in their order; a Part without items is ``[]``."""
    return {part.kind: [one.id for one in part.items] for part in view.parts}


def told(digests: list) -> list:
    """The item ids of each digest, whatever their kind."""
    return [sorted(one for found in ids(digest).values() for one in found)
            for digest in digests]
