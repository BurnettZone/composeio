"""Predicates and the logic rules: the `if` of a case or a move, the roll-ups and held_for.

IF-SPE-RULE-CASES (the predicates "<op> <value>", held_for, seen_within, becomes, in, verdict), IF-SPE-RULE-ROLL-UP
(all_of, any_of, none_of, worst_of, count_of, three-valued), REQ-SPE-THREE-VALUED-INPUTS, REQ-SPE-SEEN-WITHIN-BROKER-AGE.
Every node of a rule is tested on every tick, so that a stateful predicate (becomes, held_for) sees every tick even
when a case before it already decided.
"""

from __future__ import annotations

import dataclasses
import operator
import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ._base import (UNKNOWN, ProfileError, Where, all3, any3, check_keys, check_list, check_name, not3, number,
                    seconds, text, unique)
from ._tick import Node, Tick

NO_DETAIL = None

_COMPARE = re.compile(r"^\s*(==|!=|<=|>=|<|>)\s*(.*?)\s*$")
_ORDERED = {"<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge}
VERDICTS = ("fresh", "stale", "expired", "not_yet_judged", "unknown")


class Judgement(NamedTuple):
    """What a rule decided in one tick: its value (or UNKNOWN, or KEEP), the _why rule field, and for a state machine
    the payload of its phase, the time it entered it and the extra _why fields."""

    value: Any
    label: str
    detail: Any = NO_DETAIL
    since: float | None = None
    extra: dict | None = None


# ---------------------------------------------------------------------------------------------------------------------
# Predicates on one name
# ---------------------------------------------------------------------------------------------------------------------

class Compare(Node):
    """{<ns>: "<op> <value>"}: == and != compare as strings, the other operators as floats."""

    def __init__(self, name: str, spec: str, where: Where):
        match = _COMPARE.match(spec)
        if match is None or not match[2]:
            where.fail(f"{spec!r} is not a predicate such as \"== open\" or \"< 20\"")
        self.name, self.op, self.literal = name, match[1], match[2]
        if self.op in _ORDERED and number(self.literal) is None:
            where.fail(f"{spec!r} compares as a number, and {self.literal!r} is not one")

    def reads(self):
        return [self.name]

    def test(self, tick):
        known, value = tick.known(self.name)
        if not known:
            return None
        if self.op == "==":
            return text(value) == self.literal
        if self.op == "!=":
            return text(value) != self.literal
        found = number(value)
        return found is not None and _ORDERED[self.op](found, number(self.literal))


class InList(Node):
    """{<ns>: {in: [..]}}: the value is one of the list."""

    def __init__(self, name: str, items: Any, where: Where):
        self.name = name
        self.items = [text(i) for i in check_list(items, where)]

    def reads(self):
        return [self.name]

    def test(self, tick):
        known, value = tick.known(self.name)
        return text(value) in self.items if known else None


class VerdictIs(Node):
    """{<ns>: {verdict: v}} reads the receiver's verdict itself; an absent name's verdict is
    "unknown"."""

    def __init__(self, name: str, verdict: Any, where: Where):
        if verdict not in VERDICTS:
            where.fail(f"{verdict!r} is not a verdict ({', '.join(VERDICTS)})")
        self.name, self.verdict = name, verdict

    def reads(self):
        return [self.name]

    def test(self, tick):
        item = tick.read(self.name)
        return (item.get("verdict", "fresh") if item is not None else "unknown") == self.verdict


class Becomes(Node):
    """{<ns>: {becomes: v}}: true only in the tick where the value changes to v; the first value after none is a
    change. An unknown reading is unknown and leaves the last known value as it was."""

    STATE = ("prev",)

    def __init__(self, name: str, value: Any, where: Where):
        self.name, self.wanted, self.prev = name, text(value), None

    def reads(self):
        return [self.name]

    def test(self, tick):
        known, value = tick.known(self.name)
        if not known:
            return None
        now = text(value)
        was, self.prev = self.prev, now
        return now == self.wanted and was != self.wanted


class SeenWithin(Node):
    """{<ns>: {seen_within: W}}: the table of REQ-SPE-SEEN-WITHIN-BROKER-AGE, exempt from the unknown rule of REQ-SPE-THREE-VALUED-INPUTS.

    True when the name's last counted time lies inside [now - W, now) (FIRST); otherwise false only when the
    window is watched in full, and for a name never heard only after its own first wait; unknown otherwise.
    """

    def __init__(self, name: str, window: Any, where: Where):
        self.name, self.window = name, seconds(window, where)

    def reads(self):
        return [self.name]

    def test(self, tick):
        last = tick.clock.count(self.name, tick.read(self.name))
        if last is not None and tick.now - last < self.window:
            return True
        if last is None and tick.waiting(self.name):
            return None
        return False if tick.clock.watched_from(tick.now - self.window) else None


class Truthy(Node):
    """A bare name as a roll-up operand: true iff its value reads "true"; unknown by REQ-SPE-THREE-VALUED-INPUTS."""

    def __init__(self, name: str):
        self.name = name

    def reads(self):
        return [self.name]

    def test(self, tick):
        known, value = tick.known(self.name)
        return text(value) == "true" if known else None


class Conj(Node):
    """The entries of one `if` mapping, all of which must hold (three-valued AND)."""

    def __init__(self, nodes: list[Node]):
        self.nodes = nodes

    def reads(self):
        return unique(n for node in self.nodes for n in node.reads())

    def children(self):
        return tuple(self.nodes)

    def test(self, tick):
        return all3([node.test(tick) for node in self.nodes])


_PREDICATES = {"seen_within": SeenWithin, "becomes": Becomes, "in": InList, "verdict": VerdictIs}


def _entry(key: Any, value: Any, where: Where) -> Node:
    if key in ROLL_UPS:
        return ROLL_UPS[key](of=value, _at=where)
    check_name(key, where)
    if isinstance(value, str):
        return Compare(key, value, where)
    check_keys(value, where, _PREDICATES)
    if len(value) != 1:
        where.fail("a predicate on a name is one of seen_within, becomes, in and verdict")
    (kind, arg), = value.items()
    return _PREDICATES[kind](key, arg, where.at(kind))


def parse_if(spec: Any, where: Where) -> Node:
    """An `if`: a mapping of names to predicates, with roll-ups over predicates and an optional held_for."""
    if not isinstance(spec, dict) or not spec:
        where.fail("an if is a non-empty mapping of names to predicates")
    if "held_for" in spec:
        rest = {k: v for k, v in spec.items() if k != "held_for"}
        return HeldFor(condition=rest, held_for=spec["held_for"], _at=where)
    return Conj([_entry(key, value, where.at(key)) for key, value in spec.items()])


def parse_operand(spec: Any, where: Where) -> Node:
    if isinstance(spec, str):
        return Truthy(check_name(spec, where))
    return parse_if(spec, where)


# ---------------------------------------------------------------------------------------------------------------------
# The rule classes (one per rule kind, IF-SPE-LIBRARY-CLASSES)
# ---------------------------------------------------------------------------------------------------------------------

class Rule(Node):
    """The base of every rule class. A rule is built from keyword arguments spelled as the YAML keys or by
    from_spec(mapping, *, name=None); instance(key) gives a copy with its own state named <name>/<key>;
    evaluate() runs a bare rule as one fact named by its name."""

    KIND = ""
    SPEC_KEYS: tuple = ((), ())       # (allowed, required) keys of the YAML mapping of the kind

    def judge(self, tick: Tick) -> Judgement:
        return Judgement(_value3(self.test(tick)), self.KIND)

    def instance(self, key: str):
        return dataclasses.replace(self, name=_join(self.name, key))

    @classmethod
    def from_spec(cls, spec: Any, *, name: str | None = None):
        return cls.build(spec, Where(), name)

    @classmethod
    def build(cls, spec: Any, where: Where, name: str | None):
        allowed, required = cls.SPEC_KEYS
        check_keys(spec, where, allowed, required)
        return cls(name=name, _at=where, **spec)

    def evaluate(self, inputs, now, *, first_wait=None, watching=True, time_trusted=True):
        """Evaluate a bare rule: its changes are named by its name; a rule with no name is refused."""
        if self.name is None:
            raise ProfileError("a bare rule is evaluated only with a name", key="name")
        from ._profile import solo_runner  # noqa: PLC0415 (the runner is built on the rule classes)
        return solo_runner(self).evaluate(inputs, now, first_wait=first_wait, watching=watching,
                                          time_trusted=time_trusted)


def _join(name: str | None, key: str) -> str | None:
    return None if name is None else f"{name}/{key}"


def _value3(result: bool | None) -> Any:
    return UNKNOWN if result is None else result


def _rule(cls):
    """The dataclass form every rule class takes: keyword-only, identity equality, a place for its errors."""
    return dataclass(kw_only=True, eq=False)(cls)


@_rule
class HeldFor(Rule):
    """held_for: the whole `if` it sits in has been true continuously for that long. An unknown or false
    reading ends the run; the time the run began is saved state."""

    condition: dict
    held_for: Any
    name: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "held_for"
    STATE = ("began",)

    @classmethod
    def build(cls, spec, where, name):
        if not isinstance(spec, dict) or "held_for" not in spec:
            where.at("held_for").fail("held_for is missing")
        rest = {k: v for k, v in spec.items() if k != "held_for"}
        return cls(name=name, condition=rest, held_for=spec["held_for"], _at=where)

    def __post_init__(self):
        at = self._at or Where()
        self._cond = parse_if(self.condition, at)
        self._seconds = seconds(self.held_for, at.at("held_for"))
        self.began = None

    def reads(self):
        return self._cond.reads()

    def children(self):
        return (self._cond,)

    def test(self, tick):
        result = self._cond.test(tick)
        if result is not True:
            self.began = None
            return result
        if self.began is None:
            self.began = tick.now
        return tick.now - self.began >= self._seconds


class _RollUp(Rule):
    """all_of, any_of, none_of and count_of over a list of names or predicates (IF-SPE-RULE-ROLL-UP)."""

    @classmethod
    def build(cls, spec, where, name):
        return cls(name=name, of=spec, _at=where)

    def __post_init__(self):
        at = self._at or Where()
        self._operands = [parse_operand(o, at.at(i)) for i, o in enumerate(check_list(self.of, at))]

    def reads(self):
        return unique(n for o in self._operands for n in o.reads())

    def children(self):
        return tuple(self._operands)

    def results(self, tick):
        return [o.test(tick) for o in self._operands]


@_rule
class AllOf(_RollUp):
    of: list
    name: str | None = None
    _at: Any = field(default=None, repr=False)
    KIND = "all_of"

    def test(self, tick):
        return all3(self.results(tick))


@_rule
class AnyOf(_RollUp):
    of: list
    name: str | None = None
    _at: Any = field(default=None, repr=False)
    KIND = "any_of"

    def test(self, tick):
        return any3(self.results(tick))


@_rule
class NoneOf(_RollUp):
    of: list
    name: str | None = None
    _at: Any = field(default=None, repr=False)
    KIND = "none_of"

    def test(self, tick):
        return not3(any3(self.results(tick)))


@_rule
class CountOf(_RollUp):
    """The number of operands that hold; unknown when any operand is unknown."""

    of: list
    name: str | None = None
    _at: Any = field(default=None, repr=False)
    KIND = "count_of"

    def judge(self, tick):
        results = self.results(tick)
        if any(r is None for r in results):
            return Judgement(UNKNOWN, self.KIND)
        return Judgement(sum(1 for r in results if r is True), self.KIND)


@_rule
class WorstOf(Rule):
    """worst_of: {of: [names], order: [best .. worst]}: the worst value of the list in that order. A value not
    in the order reads unknown; a known worst value decides even when another operand is unknown."""

    of: list
    order: list
    name: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "worst_of"
    SPEC_KEYS = (("of", "order"), ("of", "order"))

    def __post_init__(self):
        at = self._at or Where()
        self._names = [check_name(n, at.at("of", i)) for i, n in enumerate(check_list(self.of, at.at("of")))]
        self._order = [text(v) for v in check_list(self.order, at.at("order"))]

    def reads(self):
        return list(self._names)

    def judge(self, tick):
        ranks = [self._rank(tick, n) for n in self._names]
        known = [r for r in ranks if r is not None]
        if len(known) < len(ranks) and (not known or max(known) < len(self._order) - 1):
            return Judgement(UNKNOWN, self.KIND)
        return Judgement(self.order[max(known)], self.KIND)

    def _rank(self, tick, name):
        known, value = tick.known(name)
        if not known or text(value) not in self._order:
            return None
        return self._order.index(text(value))


ROLL_UPS = {"all_of": AllOf, "any_of": AnyOf, "none_of": NoneOf}
