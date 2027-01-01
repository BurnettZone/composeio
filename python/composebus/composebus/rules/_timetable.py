"""The timetable rule kind: a fact whose value comes from time windows (IF-SPE-MODES-AND-SCHEDULE). The prose of the specs calls it a schedule.

`now` is POSIX seconds on the injected clock and is converted to local time with the profile's IANA time zone; no
clock is read here. Times of day are half-open [opens, closes); days and season days are whole.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import field
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ._base import UNKNOWN, Where, check_keys, check_list
from ._logic import Judgement, Rule, _rule

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")
_MONTH_DAY = re.compile(r"^(\d\d)-(\d\d)$")
_ONE_DAY = dt.timedelta(days=1)


def zone_of(name: Any, where: Where) -> ZoneInfo:
    if not isinstance(name, str) or not name:
        where.fail("a timezone is an IANA name such as Europe/London")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        where.fail(f"{name!r} is not an IANA time zone")


def _clock(value: Any, where: Where) -> dt.time:
    match = _CLOCK.match(value) if isinstance(value, str) else None
    if match is None:
        where.fail(f"{value!r} is not a time of day such as \"22:00\"")
    return dt.time(int(match[1]), int(match[2]), int(match[3] or 0))


def _month_day(value: Any, where: Where) -> tuple[int, int]:
    match = _MONTH_DAY.match(value) if isinstance(value, str) else None
    try:
        dt.date(2000, int(match[1]), int(match[2]))
    except (TypeError, ValueError):
        where.fail(f"{value!r} is not a month and day such as \"11-01\"")
    return int(match[1]), int(match[2])


def _instant(day: dt.date, at: dt.time, zone: ZoneInfo) -> float:
    """The instant of a local wall time: fold 0 for a repeated time; for a time that does not exist (spring forward)
    the first existing instant after it."""
    wall = dt.datetime.combine(day, at)
    first = wall.replace(tzinfo=zone).timestamp()
    if dt.datetime.fromtimestamp(first, zone).replace(tzinfo=None) == wall:
        return first
    low, high = int(wall.replace(tzinfo=zone, fold=1).timestamp()), int(first) + 1
    while low < high:
        middle = (low + high) // 2
        if dt.datetime.fromtimestamp(middle, zone).replace(tzinfo=None) >= wall:
            high = middle
        else:
            low = middle + 1
    return float(low)


class _Window(NamedTuple):
    days: tuple[int, ...]
    opens: dt.time
    closes: dt.time
    season: tuple | None
    then: Any

    def holds(self, now: float, zone: ZoneInfo) -> bool:
        today = dt.datetime.fromtimestamp(now, zone).date()
        return any(self._holds_from(day, now, zone) for day in (today - _ONE_DAY, today))

    def _holds_from(self, day: dt.date, now: float, zone: ZoneInfo) -> bool:
        """Whether the window that starts on `day` (the day it belongs to) holds `now`."""
        if day.weekday() not in self.days or not self._in_season(day):
            return False
        end_day = day if self.opens < self.closes else day + _ONE_DAY
        return _instant(day, self.opens, zone) <= now < _instant(end_day, self.closes, zone)

    def _in_season(self, day: dt.date) -> bool:
        if self.season is None:
            return True
        opens, closes = self.season
        here = (day.month, day.day)
        return opens <= here <= closes if opens <= closes else (here >= opens or here <= closes)


def _window(spec, where) -> _Window:
    check_keys(spec, where, ("days", "opens", "closes", "season", "then"), ("opens", "closes", "then"))
    days = spec.get("days", list(DAYS))
    for i, day in enumerate(check_list(days, where.at("days"))):
        if day not in DAYS:
            where.at("days", i).fail(f"{day!r} is not a day ({', '.join(DAYS)})")
    season = spec.get("season")
    if season is not None:
        check_keys(season, where.at("season"), ("opens", "closes"), ("opens", "closes"))
        season = (_month_day(season["opens"], where.at("season", "opens")),
                  _month_day(season["closes"], where.at("season", "closes")))
    return _Window(tuple(DAYS.index(d) for d in days), _clock(spec["opens"], where.at("opens")),
                   _clock(spec["closes"], where.at("closes")), season, spec["then"])


@_rule
class Timetable(Rule):
    """timetable: {windows: [{days, opens, closes, season, then}], otherwise}: the `then` of the first window that
    holds now, else otherwise (false when not written). While time is not trusted it reads unknown. A window
    whose opens is later than its closes crosses midnight and belongs to the day it starts; a season whose opens is
    later than its closes wraps the year. The time zone is the profile's (or, for a bare rule, timezone=)."""

    windows: list
    otherwise: Any = False
    timezone: str | None = None
    name: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "timetable"
    SPEC_KEYS = (("windows", "otherwise"), ("windows",))

    @classmethod
    def from_spec(cls, spec, *, name=None, timezone=None):
        rule = cls.build(spec, Where(), name)
        if timezone is not None:
            rule.zone = zone_of(timezone, Where(("timezone",)))
        return rule

    def instance(self, key: str):
        copy = super().instance(key)
        copy.zone = self.zone          # the zone from_spec or the profile gave is not a field
        return copy

    def __post_init__(self):
        at = self._at or Where()
        self._windows = [_window(w, at.at("windows", i)) for i, w in enumerate(check_list(self.windows, at.at("windows")))]
        self.zone = zone_of(self.timezone, Where(("timezone",))) if self.timezone is not None else None

    def judge(self, tick):
        if not tick.time_trusted:
            return Judgement(UNKNOWN, "timetable:untrusted")
        if self.zone is None:
            Where(("timezone",)).fail("a timetable needs a time zone")
        for i, window in enumerate(self._windows):
            if window.holds(tick.now, self.zone):
                return Judgement(window.then, f"timetable:windows[{i}]")
        return Judgement(self.otherwise, "timetable:otherwise")
