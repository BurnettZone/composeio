"""The rule kinds on inputs: cases, count_within and the chain of built transforms.

IF-SPE-RULE-CASES, IF-SPE-RULE-COUNT-WITHIN, IF-SPE-RULE-CHAIN.
"""

from __future__ import annotations

from dataclasses import field
from typing import Any

from .. import transforms
from ._base import KEEP, UNKNOWN, Where, check_keys, check_list, check_name, counted_time, seconds, text
from ._logic import Judgement, Rule, _rule, parse_if
from ._tick import Node


@_rule
class Cases(Rule):
    """cases: [{if, then}], otherwise: first match wins; a false case is skipped, the first unknown one stops the
    reading and the fact takes on_unknown (REQ-SPE-THREE-VALUED-INPUTS). otherwise is false when not written."""

    cases: list
    otherwise: Any = False
    name: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "cases"

    @classmethod
    def build(cls, spec, where, name):
        if isinstance(spec, dict):
            check_keys(spec, where, ("cases", "otherwise"), ("cases",))
            return cls(name=name, cases=spec["cases"], otherwise=spec.get("otherwise", False), _at=where.at("cases"))
        return cls(name=name, cases=spec, _at=where)

    def __post_init__(self):
        at = self._at or Where()
        self._conds, self._thens = [], []
        for i, case in enumerate(check_list(self.cases, at)):
            check_keys(case, at.at(i), ("if", "then"), ("if", "then"))
            self._conds.append(parse_if(case["if"], at.at(i, "if")))
            self._thens.append(case["then"])

    def reads(self):
        return [n for cond in self._conds for n in cond.reads()]

    def children(self):
        return tuple(self._conds)

    def judge(self, tick):
        results = [cond.test(tick) for cond in self._conds]
        for i, result in enumerate(results):
            if result is True:
                return Judgement(self._thens[i], f"cases[{i}]")
            if result is None:
                return Judgement(UNKNOWN, f"cases[{i}]")
        return Judgement(self.otherwise, "otherwise")


@_rule
class CountWithin(Rule):
    """count_within: {namespace, within, at_least?}: the arrivals of an event name, or the changes
    of value of a state name (the first value after none is one), whose counted time lies in [now - within, now).
    With at_least the value is count >= at_least, else the count. An input may carry kind "event" or "state" (the
    default): the host knows the declared type of the name. As seen_within over an unwatched window: a
    count that already reaches at_least reads true, anything else is unknown; in a watched window it is never unknown
    merely because nothing arrived. Its counted times are saved state."""

    namespace: str
    within: Any
    at_least: Any = None
    name: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "count_within"
    SPEC_KEYS = (("namespace", "within", "at_least"), ("namespace", "within"))
    STATE = ("times", "last_text", "last_arrival")

    def __post_init__(self):
        at = self._at or Where()
        check_name(self.namespace, at.at("namespace"))
        self._within = seconds(self.within, at.at("within"))
        if self.at_least is not None and (isinstance(self.at_least, bool) or not isinstance(self.at_least, int)):
            at.at("at_least").fail("at_least is a whole number")
        self.times, self.last_text, self.last_arrival = [], None, None

    def reads(self):
        return [self.namespace]

    def judge(self, tick):
        item = tick.read(self.namespace)
        if item is not None and item.get("arrived_at") != self.last_arrival:
            self._take(item)
        self.times = [t for t in self.times if tick.now - t < self._within]
        count = len(self.times)
        reached = self.at_least is not None and count >= self.at_least
        if not reached and not tick.clock.watched_from(tick.now - self._within):
            return Judgement(UNKNOWN, self.KIND)
        return Judgement(count if self.at_least is None else reached, self.KIND)

    def _take(self, item):
        self.last_arrival = item.get("arrived_at")
        value, at = text(item.get("value")), counted_time(item)
        changed = item.get("kind") == "event" or value != self.last_text
        self.last_text = value
        if at is not None and changed:
            self.times.append(at)


class _Built(Node):
    """A built transform of composebus.transforms, reused unchanged (deadzone, threshold, linear, lookup)."""

    def __init__(self, transform):
        self.transform = transform

    def apply(self, value, now):
        return self.transform.apply(value)


class _RateLimit(Node):
    """rate_limit: <duration>: a value is suppressed when it comes sooner than that after the last one passed. The
    built RateLimit reads time.monotonic, which an injected clock forbids, so the rule is kept here on `now`."""

    STATE = ("last",)

    def __init__(self, interval: float):
        self.interval, self.last = interval, None

    def apply(self, value, now):
        if self.last is not None and now - self.last < self.interval:
            return None
        self.last = now
        return value


class _Debounce(Node):
    """debounce: <duration>, the built Debounce's meaning on `now`: a value passes only when a later arrival repeats
    it after the window, and only once; debounce is not a timer (held_for is)."""

    STATE = ("pending", "pending_since", "emitted")

    def __init__(self, duration: float):
        self.duration, self.pending, self.pending_since, self.emitted = duration, None, 0.0, None

    def apply(self, value, now):
        if value != self.pending:
            self.pending, self.pending_since = value, now
            return None
        if now - self.pending_since >= self.duration and value != self.emitted:
            self.emitted = value
            return value
        return None


def _linear(spec, where):
    check_keys(spec, where, ("in_range", "out_range"), ("in_range", "out_range"))
    return _Built(transforms.Scale(spec["in_range"], spec["out_range"]))


def _lookup(spec, where):
    if not isinstance(spec, dict) or not spec:
        where.fail("a lookup is a non-empty mapping from a value to a value")
    return _Built(transforms.Map(spec))


def _deadzone(spec, where):
    if isinstance(spec, bool) or not isinstance(spec, (int, float)):
        where.fail("a deadzone is a number")
    return _Built(transforms.Deadzone(spec))


def _threshold(spec, where):
    for i, level in enumerate(check_list(spec, where)):
        check_keys(level, where.at(i), ("above", "emit"), ("above", "emit"))
    return _Built(transforms.Threshold(spec))


_STEPS = {
    "lookup": _lookup,
    "linear": _linear,
    "deadzone": _deadzone,
    "threshold": _threshold,
    "rate_limit": lambda spec, where: _RateLimit(seconds(spec, where)),
    "debounce": lambda spec, where: _Debounce(seconds(spec, where)),
}


@_rule
class Chain(Rule):
    """chain: {namespace, steps: [<step>, ...]}: the built transforms on one source, in order. A
    step runs once per arrival of the source; a step that suppresses (a lookup miss) leaves the fact's value as it
    was. A source with no fresh value is unknown (REQ-SPE-SILENT-INPUT-VALUE)."""

    namespace: str
    steps: list
    name: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "chain"
    SPEC_KEYS = (("namespace", "steps"), ("namespace", "steps"))
    STATE = ("out", "has_out", "last_arrival")

    def __post_init__(self):
        at = self._at or Where()
        check_name(self.namespace, at.at("namespace"))
        self._steps = [self._step(s, at.at("steps", i)) for i, s in enumerate(check_list(self.steps, at.at("steps")))]
        self.out, self.has_out, self.last_arrival = None, False, None

    @staticmethod
    def _step(spec, where):
        check_keys(spec, where, _STEPS)
        if len(spec) != 1:
            where.fail("a step is exactly one of " + ", ".join(_STEPS))
        (kind, arg), = spec.items()
        return _STEPS[kind](arg, where.at(kind))

    def reads(self):
        return [self.namespace]

    def children(self):
        return tuple(self._steps)

    def judge(self, tick):
        known, value = tick.known(self.namespace)
        if not known:
            return Judgement(UNKNOWN, self.KIND)
        arrival = tick.inputs[self.namespace].get("arrived_at")
        if arrival != self.last_arrival:
            self.last_arrival = arrival
            self._run(value, tick.now)
        return Judgement(self.out if self.has_out else KEEP, self.KIND)

    def _run(self, value, now):
        for step in self._steps:
            value = step.apply(value, now)
            if value is None:
                return
        self.out, self.has_out = value, True
