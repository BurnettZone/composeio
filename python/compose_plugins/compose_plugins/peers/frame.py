"""The notice frame: its data classes, the one check of it, and the line for a person.

A frame is the value of a STATE message named ``notice/<audience>/<kind>``. Both sides use the
same check: an Emitter reads its own frame before it sends it, a Collector every frame it hears.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone, tzinfo

NOBODY = "nobody"  # the reserved audience of an emitter that has none
MAX_ITEMS, MAX_ID, MAX_TEXT, MAX_FRAGMENT = 20, 128, 60, 40
SILENT_PERIODS = 3  # an emitter is silent, and a validity may end, after this many periods
WHENS = ("now", "after", "ride")
#: the range of an ``as_of`` or a ``since``, both ends inside; a frame with a time outside is bad
EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)
LATEST = datetime(2200, 1, 1, tzinfo=timezone.utc)
#: the largest frame, written as JSON; a larger one is bad (a right one is under 8 kB)
MAX_FRAME_BYTES = 256 * 1024
#: what a reader takes of a sender's numbers: a value outside is clamped into the range, and
#: the frame counts as ``clamped``. ``validity_s`` stays at least three of the clamped periods.
PERIOD_RANGE = (0.5, 3600.0)
LONGEST_S = 30 * 86400.0  # the most of ``validity_s`` and of an item's ``after_s``
MAX_TOTAL = 1_000_000

#: the door: the most characters of each text that a sender controls, checked before a frame is
#: read, kept or keyed. A field over its limit makes the frame bad. Those of an item are ``id``,
#: ``text`` and ``since``. ``status`` and ``when`` are compared with their few words, and the
#: unknown fields of a frame are held nowhere: they count toward the frame's 256 KiB
FIELD_MAX = {"instance": 33, "emitter": 32, "audience": 64, "kind": 32, "as_of": 24,
             "fragment": MAX_FRAGMENT}
ITEM_FIELD_MAX = {"id": MAX_ID, "text": MAX_TEXT, "since": 24}
MAX_NAME = len("notice/") + FIELD_MAX["audience"] + 1 + FIELD_MAX["kind"]  # the name of a notice

AUDIENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
WORD = re.compile(r"[a-z][a-z0-9_-]{0,31}")  # a kind, or an emitter's name
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_RANDOM = re.compile(r"-[0-9a-f]{8}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@dataclass(frozen=True)
class Item:
    """One thing that is pending. ``when`` says how it is told: ``now`` at once, ``after`` when
    it is ``after_s`` old (None: the emitter's own ``after_s``), ``ride`` only beside others.
    One that was told is told again when it becomes ``now``, but only the first time."""

    id: str
    since: datetime
    when: str = "after"
    after_s: "float | None" = None
    text: str = ""

    @property
    def starts_turn(self) -> bool:
        """True when this item, once due, may start the turn of an idle agent."""
        return self.when != "ride"


@dataclass(frozen=True)
class State:
    """All that is pending for one audience, and the words for it, such as ``2 mail``. Of more
    than 20 items the newest are sent, the urgent ones first; the number of all goes along."""

    items: "tuple[Item, ...]" = ()
    fragment: str = ""


@dataclass(frozen=True)
class Condition:
    """How an emitter is: ``live``, ``unreadable``, ``silent``, ``stopped``, ``not-heard-yet``."""

    state: str
    since: datetime


@dataclass(frozen=True)
class Part:
    """One kind in a View. ``summary`` is set when there are too many items to list them, and
    ``as_of`` when the source is offline: the time of its last good frame. ``total`` is the number
    of all its items in that frame, also of those that aren't in ``items``."""

    kind: str
    emitter: str
    fragment: str
    items: "tuple[Item, ...]"
    summary: "str | None"
    as_of: "datetime | None"
    total: int = 0


@dataclass(frozen=True)
class View:
    """What is open for one audience, and the condition of every emitter. Kinds with a ``now``
    item come first, then those with ``after``; in each the kind that holds the oldest item."""

    audience: str
    parts: "tuple[Part, ...]"
    conditions: "Mapping[str, Condition]"


@dataclass(frozen=True)
class Digest(View):
    """A View to deliver. Answer for its ``ticket`` with ``confirmed``, ``failed`` or ``held``.

    ``tells`` gives, for each kind of which it tells something, the ids that count as told once
    it is confirmed, also those behind a ``summary``. Other kinds are only shown, and their items
    come later in a digest of their own. ``ride`` items are never in it."""

    ticket: str
    tells: "Mapping[str, tuple[str, ...]]"


@dataclass(frozen=True)
class Frame:
    """A frame that was read and found right, its numbers clamped into their ranges;
    ``clamped`` is True when one of them was outside."""

    emitter: str
    instance: str
    audience: str
    kind: str
    period_s: float
    status: str
    as_of: datetime
    fragment: str
    total: int
    items: "tuple[Item, ...]"
    validity_s: "float | None"
    clamped: bool = False


def is_number(value, low: float = 0.0) -> bool:
    """A finite number from *low*; a bool is none."""
    try:
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value >= low)
    except OverflowError:  # an int too large for a float
        return False


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def matches(pattern: re.Pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def wrong(name: str, value, example: str) -> ValueError:
    """The refusal of a setting: its name, its value and a right example."""
    return ValueError(f"{name} = {value!r} is not allowed; right is, for example, {example}")


def utc_text(moment: datetime) -> str:
    """UTC with three fraction digits and ``Z``."""
    if moment.utcoffset() is None:
        raise ValueError(f"{moment!r} has no time zone")
    moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment.isoformat(timespec="milliseconds") + "Z"


def fit(text: str, most: int) -> str:
    """*text* with spaces for control characters, cut to *most* characters with an ellipsis."""
    text = _CONTROL.sub(" ", text)
    return text if len(text) <= most else text[:most - 1] + "…"


def _need(right: bool, field: str) -> None:
    if not right:
        raise ValueError(f"the frame's {field} is wrong")


def _read_utc(value, field: str) -> datetime:
    _need(matches(_UTC, value), field)
    return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)


def _read_time(value, field: str) -> datetime:
    """A UTC text within the range of a frame's times."""
    moment = _read_utc(value, field)
    _need(EARLIEST <= moment <= LATEST, field)
    return moment


def _read_text(value, most: int, field: str) -> str:
    _need(isinstance(value, str) and len(value) <= most and not _CONTROL.search(value), field)
    return value


def _read_item(value: dict) -> Item:
    when = value["when"]
    _need(when in WHENS, "when")
    _need(("after_s" in value) == (when == "after"), "after_s")
    _need(when != "after" or is_number(value["after_s"]), "after_s")
    _need(value["id"] != "", "id")
    return Item(_read_text(value["id"], MAX_ID, "id"), _read_time(value["since"], "since"), when,
                value.get("after_s"), _read_text(value["text"], MAX_TEXT, "text"))


def item_order(value: dict) -> tuple:
    """The place of an item as it stands in a frame."""
    return WHENS.index(value["when"]), value["since"], value["id"]


def cut(values: "list[dict]") -> "list[dict]":
    """At most 20 of *values*, which are in their order: ``now`` stays before ``after`` before
    ``ride``, and of one sort the newest stay, so that a new item is always among them."""
    kept = sorted(reversed(values), key=lambda value: WHENS.index(value["when"]))[:MAX_ITEMS]
    return sorted(kept, key=item_order)


def read_items(values: list) -> "tuple[Item, ...]":
    """The items of a frame, or ValueError when one is wrong, double or in the wrong place."""
    _need(isinstance(values, list), "items")
    items = tuple(_read_item(value) for value in values)
    _need(len({item.id for item in items}) == len(items), "id")
    _need(values == sorted(values, key=item_order), "order of items")
    return items


def is_too_big(value, most: int = MAX_FRAME_BYTES) -> bool:
    """Whether *value*, written as JSON, takes more than *most* bytes, about; it stops counting
    there, so a huge value costs no more than a right one."""
    size, left = 0, [value]
    while left:
        one = left.pop()
        if isinstance(one, str):
            size += 2 + (len(one) if len(one) > most else len(one.encode("utf-8", "replace")))
        elif isinstance(one, dict):
            size += 2 + 2 * len(one)
            if size <= most:
                left.extend(one)
                left.extend(one.values())
        elif isinstance(one, (list, tuple)):
            size += 2 + len(one)
            if size <= most:
                left.extend(one)
        else:
            size += 8
        if size > most:
            return True
    return False


def is_newer_version(value) -> bool:
    return isinstance(value, dict) and is_int(value.get("v")) and value["v"] > 1


def _fits(field: str, value, most: int) -> None:
    _need(not isinstance(value, str) or len(value) <= most, field)


def check_door(name: str, value: dict) -> None:
    """Raises ValueError when a text that the sender controls is over its limit: the name, a
    text of the frame, or one of an item. Nothing of such a frame is read, kept or keyed."""
    _fits("name", name, MAX_NAME)
    for field, most in FIELD_MAX.items():
        _fits(field, value.get(field), most)
    items = value.get("items")
    for one in items[:MAX_ITEMS + 1] if isinstance(items, list) else ():
        if isinstance(one, dict):
            for field, most in ITEM_FIELD_MAX.items():
                _fits(field, one.get(field), most)


def read_frame(name: str, value: dict) -> Frame:
    """The frame under *name*. Any exception means that it breaks the rules."""
    check_door(name, value)
    _need(is_int(value["v"]) and value["v"] == 1, "v")
    _need(matches(WORD, value["emitter"]), "emitter")
    _read_utc(value["instance"][:24], "instance")
    _need(matches(_RANDOM, value["instance"][24:]), "instance")
    _need(matches(AUDIENCE, value["audience"]) and matches(WORD, value["kind"])
          and name == f"notice/{value['audience']}/{value['kind']}", "address")
    period_s, validity_s, total = value["period_s"], value.get("validity_s"), value["total"]
    _need(is_number(period_s) and period_s > 0, "period_s")
    _need("validity_s" not in value or is_number(validity_s, SILENT_PERIODS * period_s),
          "validity_s")
    _need(isinstance(value["items"], list) and len(value["items"]) <= MAX_ITEMS, "items")
    items = read_items(value["items"])
    _need(is_int(total) and total >= len(items), "total")
    fragment = _read_text(value["fragment"], MAX_FRAGMENT, "fragment")
    _need(value["status"] in ("ok", "unreadable", "stopping"), "status")
    _need(value["status"] == "ok" or (total == 0 and not fragment), "status")
    return _clamp_frame(Frame(
        value["emitter"], value["instance"], value["audience"], value["kind"], period_s,
        value["status"], _read_time(value["as_of"], "as_of"), fragment, total, items, validity_s))


def _clamp(number: float, low: float, high: float) -> float:
    return min(max(number, low), high)


def _clamp_frame(frame: Frame) -> Frame:
    """*frame* with its numbers in their ranges; ``clamped`` when one was outside. Only the
    clamped numbers are used for anything: periods, silence, forgetting, validity, an age."""
    period = _clamp(frame.period_s, *PERIOD_RANGE)
    validity = frame.validity_s
    if validity is not None:
        validity = _clamp(validity, SILENT_PERIODS * period, LONGEST_S)
    items = tuple(item if item.after_s is None or item.after_s <= LONGEST_S
                  else replace(item, after_s=LONGEST_S) for item in frame.items)
    total = min(frame.total, MAX_TOTAL)
    if (period, validity, items, total) == (frame.period_s, frame.validity_s, frame.items,
                                            frame.total):
        return frame
    return replace(frame, period_s=period, validity_s=validity, items=items, total=total,
                   clamped=True)


def _mark(as_of, tz: "tzinfo | None") -> str:
    """`` (as of 18:40)`` in the zone *tz*, or in UTC, ending in ``Z``, where the zone can't
    show that time; `` (as of ?)`` for what is no time at all."""
    for zone, end in ((tz, ""), (timezone.utc, "Z")):
        try:
            return f" (as of {as_of.astimezone(zone):%H:%M}{end})"
        except Exception:  # noqa: BLE001 - a far time, a zone that fails, or no time: next
            continue
    return " (as of ?)"


def format_line(view: View, limit: int = 120, tz: "tzinfo | None" = None) -> str:
    """The fragments of *view* as one line of at most *limit* characters, such as
    ``2 mail (as of 18:40), 1 DSD, +2``. *tz* is the zone of the times; None: the computer's.
    It raises only for a *limit* below 60."""
    if limit < 60:
        raise wrong("limit", limit, "120")
    shown = []
    for part in view.parts:
        if part.fragment:
            mark = _mark(part.as_of, tz) if part.as_of else ""
            shown.append(fit(part.fragment, limit // 3 - len(mark)) + mark)
    line, taken = ", ".join(shown), len(shown)
    while len(line) > limit:
        taken -= 1
        line = ", ".join([*shown[:taken], f"+{len(shown) - taken}"])
    return line
