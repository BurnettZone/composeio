"""The pieces every part of composebus.rules shares: the refusal, the key path, durations, value text, Change.

No function here reads a clock. Time comes only from the `now` a caller gives (REQ-SPE-INJECTED-CLOCK).
"""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

UNKNOWN_VALUE = "unknown"          # the value a fact publishes when its deciding predicate is unknown (IF-SPE-FACTS-BLOCK)
KEEP_LAST = "keep_last"
TOLERANCE_S = 15 * 60.0            # the unwatched tolerance, a constant


class Change(NamedTuple):
    """One published change: kind is "state" (a fact, its _why, its _detail) or "event" (an emit). scope is "default", or "local" for the _why and _detail of a
    fact with explain: local."""

    name: str
    value: Any
    kind: str
    scope: str = "default"


class ProfileError(ValueError):
    """The one refusal of composebus.rules: key, line and cycle are None when they do not apply."""

    def __init__(self, message: str, *, key: str | None = None, line: int | None = None,
                 cycle: list[str] | None = None):
        super().__init__(message)
        self.message = message
        self.key = key
        self.line = line
        self.cycle = cycle

    def __str__(self) -> str:
        parts = [self.message]
        if self.key is not None:
            parts.append(f"key {self.key}")
        if self.line is not None:
            parts.append(f"line {self.line}")
        if self.cycle is not None:
            parts.append("cycle " + " -> ".join(self.cycle))
        return "; ".join(parts)


class _Unknown:
    """The judgement 'unknown' of a rule; a fact turns it into its on_unknown value."""

    def __repr__(self) -> str:
        return "UNKNOWN"


class _Keep:
    """The judgement 'no new value' of a chain whose transform suppressed (a lookup miss): the fact keeps its value."""

    def __repr__(self) -> str:
        return "KEEP"


UNKNOWN = _Unknown()
KEEP = _Keep()

_PLAIN_SEGMENT = re.compile(r'^[^.\[\]"]+$')


def _segment(key: Any) -> str:
    if isinstance(key, int):
        return f"[{key}]"
    text = str(key)
    if _PLAIN_SEGMENT.match(text):
        return "." + text
    return '."' + text.replace('"', '\\"') + '"'


class Where:
    """A place in a document: the key path from its root and the line of every key the YAML reader saw."""

    __slots__ = ("path", "lines")

    def __init__(self, path: tuple = (), lines: dict | None = None):
        self.path = path
        self.lines = lines if lines is not None else {}

    def at(self, *keys: Any) -> Where:
        return Where(self.path + keys, self.lines)

    @property
    def key(self) -> str | None:
        if not self.path:
            return None
        return "".join(_segment(k) for k in self.path).lstrip(".")

    @property
    def line(self) -> int | None:
        path = self.path
        while path:
            if path in self.lines:
                return self.lines[path]
            path = path[:-1]
        return None

    def fail(self, message: str, cycle: list[str] | None = None):
        raise ProfileError(message, key=self.key, line=self.line, cycle=cycle)


def check_keys(value: Any, where: Where, allowed, required=()) -> dict:
    """Refuse a value that is not a mapping, a key that is not allowed (in document order) and a missing key."""
    if not isinstance(value, dict):
        where.fail("a mapping is needed here")
    for key in value:
        if not isinstance(key, str) or key not in allowed:
            where.at(key).fail(f"the key {key!r} is not one the grammar knows here")
    for key in required:
        if key not in value:
            where.at(key).fail(f"the key {key!r} is missing")
    return value


def check_list(value: Any, where: Where, empty_ok: bool = False) -> list:
    if not isinstance(value, list) or (not value and not empty_ok):
        where.fail("a list is needed here" if empty_ok else "a non-empty list is needed here")
    return value


def check_name(value: Any, where: Where) -> str:
    if not isinstance(value, str) or not value.strip():
        where.fail("a name must be a non-empty string")
    return value


_DURATION = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h|d)?$")
_UNIT_S = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, None: 1.0}


def seconds(value: Any, where: Where) -> float:
    """A duration: a string with one unit (ms, s, m, h, d), or a bare number of seconds (IF-SPE-PROFILE-DOCUMENT)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    match = _DURATION.match(value.strip()) if isinstance(value, str) else None
    if match is None:
        where.fail(f"{value!r} is not a duration (seconds, or a string such as 250ms, 60s, 5m, 4h or 1d)")
    return float(match[1]) * _UNIT_S[match[2]]


def text(value: Any) -> str:
    """How a value compares in a predicate: a bool is "true" or "false", anything else str(value)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def number(value: Any) -> float | None:
    try:
        return float(text(value))
    except ValueError:
        return None


def canonical(value: Any) -> str:
    """A form of a value in which 1, 1.0 and True differ and key order does not count: the test of a change."""
    try:
        return json.dumps(value, sort_keys=True, default=repr)
    except TypeError:
        return repr(value)


def same(a: Any, b: Any) -> bool:
    return canonical(a) == canonical(b)


def counted_time(item: Any) -> float | None:
    """The counted time of one input: arrived_at when live, arrived_at less broker_age when retained
    of known age; a retained message of unknown age, and a name with no input, are no arrival."""
    if item is None or item.get("arrived_at") is None:
        return None
    age = item.get("broker_age")
    if age is not None:
        return float(item["arrived_at"]) - float(age)
    if item.get("retained", False):
        return None
    return float(item["arrived_at"])


def all3(values) -> bool | None:
    """Three-valued AND: false when any is false, unknown when none is false and any is unknown (IF-SPE-RULE-ROLL-UP)."""
    values = list(values)
    if any(v is False for v in values):
        return False
    if any(v is None for v in values):
        return None
    return True


def any3(values) -> bool | None:
    values = list(values)
    if any(v is True for v in values):
        return True
    if any(v is None for v in values):
        return None
    return False


def not3(value: bool | None) -> bool | None:
    return None if value is None else not value


def unique(names) -> list[str]:
    """The names in first-seen order, each once."""
    return list(dict.fromkeys(names))
