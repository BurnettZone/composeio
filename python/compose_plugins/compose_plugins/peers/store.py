"""Where a Collector keeps what it has told: two stores, and the marks themselves."""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from datetime import date
from pathlib import Path
from typing import Protocol

from .frame import WHENS

KEEP_DAYS = 30  # a mark goes this long after the last frame of its name
LEFT_DAYS = 1  # a mark of an item that its held name no longer has goes after this many days
MARKS_PER_NAME = 200  # the most marks under one name; above it the oldest goes, and is counted
MARKS_LIMIT = 20_000  # the most marks in all, likewise


class Store(Protocol):
    """Keeps one JSON object. Both calls may raise; a Collector goes on without it. What was told
    is kept until the 31st day after the last frame under its name, in whole days of the clock;
    an item that its name no longer sends, from the second day after it was last in a frame;
    and at most 200 under one name and 20,000 in all, so what is saved stays small."""

    def load(self) -> dict:
        """What was saved last; ``{}`` when nothing was."""

    def save(self, data: dict) -> None:
        """Keep *data* in place of what was there."""


class MemoryStore:
    """A store that lasts as long as its object."""

    def __init__(self):
        self._text = "{}"

    def load(self) -> dict:
        return json.loads(self._text)

    def save(self, data: dict) -> None:
        self._text = json.dumps(data)


class FileStore:
    """A store in one JSON file, which is replaced whole. It is for one Collector, and its
    folder must be there. A damaged file raises on ``load``."""

    def __init__(self, path: "str | os.PathLike"):
        self._path = Path(path)

    def load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"{self._path} holds no JSON object")
        return data

    def save(self, data: dict) -> None:
        new = self._path.with_name(self._path.name + ".new")
        with open(new, "w", encoding="utf-8") as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(new, self._path)


class Marks:
    """Which items were told, and as what: name of the message -> day of its last frame,
    ``{id: when}``, and for each id the last day that it was in a frame or told.

    A mark goes 30 days after the last frame of its name, but not while its item is held; and,
    under a name that is held, a mark of an item that the name doesn't hold goes once that item
    is more than a day out of its frames (``LEFT_DAYS``). There are at most ``MARKS_PER_NAME``
    marks under one name and ``MARKS_LIMIT`` in all: above them the oldest goes, the one touched
    least lately (told, or in a frame) of the name touched least lately, and counts in
    ``dropped``. ``changed`` is True while there is something to save. A frame and a step change
    only the marks that they touch, and a step of either costs time in proportion to them."""

    def __init__(self, data: object = None):
        self.changed = False
        self.dropped = 0                          # marks dropped for a limit
        self._today: "date | None" = None        # the day of the last look at each mark
        # name -> [day, {id: when}, {id: day}], the name touched least lately first
        self._names: "OrderedDict[str, list]" = OrderedDict()
        self._count = 0
        self._out: "dict[str, dict]" = {}         # name -> its saved form, as of its last change
        self._stale: "set[str]" = set()           # names whose saved form is to be made again
        for name, entry in (data.items() if isinstance(data, dict) else ()):
            try:
                day = date.fromisoformat(entry["day"])
                told = {key: when for key, when in entry["told"].items() if when in WHENS}
                seen = {key: date.fromisoformat(one) for key, one in entry.get("seen", {}).items()}
            except (AttributeError, KeyError, TypeError, ValueError):
                continue  # a damaged entry costs its own marks only
            if len(told) > MARKS_PER_NAME:              # cut at once: the newest stay
                self.dropped += len(told) - MARKS_PER_NAME
                told = dict(list(told.items())[-MARKS_PER_NAME:])
            if told:
                self._names[name] = [day, told, {key: seen.get(key, day) for key in told}]
                self._count += len(told)
                self._limit(name)
        self._stale = set(self._names)

    def to_json(self) -> dict:
        """The marks to save, the name touched least lately first, and in a name the marks as of
        its last change; a day that is the day of the name is left out. Only the names changed
        since the last call are written out again."""
        for name in self._stale:
            if name in self._names:
                day, told, seen = self._names[name]
                self._out[name] = {"day": day.isoformat(), "told": dict(told), "seen": {
                    key: one.isoformat() for key, one in seen.items() if one != day}}
            else:
                self._out.pop(name, None)
        self._stale.clear()
        return {name: self._out[name] for name in self._names}

    def get(self, name: str, item_id: str) -> "str | None":
        return self._names[name][1].get(item_id) if name in self._names else None

    def add(self, name: str, day: date, told: "dict[str, str]") -> None:
        if not told and name not in self._names:
            return
        entry = self._names.setdefault(name, [day, {}, {}])
        self._names.move_to_end(name)
        self._day(name, entry, day)
        for key, when in told.items():
            if entry[1].get(key) != when or entry[2].get(key) != day:
                self.changed = True
                self._stale.add(name)
            self._count += key not in entry[1]
            entry[1].pop(key, None)
            entry[1][key], entry[2][key] = when, day  # at the end: the newest
        self._limit(name)

    def heard(self, name: str, day: date, here: "set[str]", whole: bool) -> None:
        """A frame came under *name* on *day* with the ids *here*. When it lists all there is
        (*whole*), what was told and isn't there is closed."""
        entry = self._names.get(name)
        if entry is None:
            return
        self._names.move_to_end(name)
        self._day(name, entry, day)
        if whole:
            for key in [key for key in entry[1] if key not in here]:
                self._drop(name, entry, key)
        for key in here:
            if key in entry[1]:
                entry[1][key] = entry[1].pop(key)  # touched: to the end
                if entry[2][key] != day:
                    entry[2][key], self.changed = day, True
                    self._stale.add(name)

    def forget(self, today: date, held: "dict[str, set[str]]") -> None:
        """Drop the marks whose name was last heard too long ago, but none of a *held* item; and,
        once a day, those of a held name whose item has been out of its frames too long."""
        for name, entry in list(self._names.items()):
            if (today - entry[0]).days > KEEP_DAYS:
                here = held.get(name, ())
                for key in [key for key in entry[1] if key not in here]:
                    self._drop(name, entry, key)
        if today == self._today:
            return
        self._today = today
        for name, here in held.items():
            entry = self._names.get(name)
            for key in [key for key, day in (entry[2].items() if entry else ())
                        if key not in here and (today - day).days > LEFT_DAYS]:
                self._drop(name, entry, key)

    def _limit(self, name: str) -> None:
        """Drop the oldest marks above the limits, and count them."""
        entry = self._names.get(name)
        while entry is not None and len(entry[1]) > MARKS_PER_NAME:
            self._drop(name, entry, next(iter(entry[1])))
            self.dropped += 1
        while self._count > MARKS_LIMIT:
            oldest, entry = next(iter(self._names.items()))
            if self._count - MARKS_LIMIT >= len(entry[1]):   # the whole name goes, at once
                self._count, self.dropped = (self._count - len(entry[1]),
                                             self.dropped + len(entry[1]))
                del self._names[oldest]
                self._stale.add(oldest)
                self.changed = True
                continue
            self._drop(oldest, entry, next(iter(entry[1])))
            self.dropped += 1

    def _day(self, name: str, entry: list, day: date) -> None:
        if entry[0] != day:
            entry[0], self.changed = day, True
            self._stale.add(name)

    def _drop(self, name: str, entry: list, key: str) -> None:
        del entry[1][key], entry[2][key]
        self._count -= 1
        self.changed = True
        self._stale.add(name)
        if not entry[1]:
            del self._names[name]
