"""Facts, emits, overrides and the profile, and the runner that evaluates them (IF-SPE-FACTS-BLOCK, IF-SPE-EMITS,
IF-SPE-WHY-STATE, IF-SPE-RULE-HOST-API, IF-SPE-OVERRIDES of the engine spec).

evaluate() returns only changes: every fact's value before its _why and _detail, the facts in the order the
profile declares them (derive, then modes), the events after the state that caused them. The library keeps no
registry and never reads a clock; the reassert is the engine's.

A saved state carries to another version of the same profile (IF-SPE-RULE-HOST-API, save and restore). Each fact crosses by itself: one whose definition is unchanged restores exactly; a new one, or one whose
definition changed, starts fresh, as at a first load; a removed one is dropped. What belongs to no one fact crosses by
what it belongs to: the watch clock always, a counted time with its name while a fact still reads it, an emit's last
fired time while the emit is unchanged, and an override with its unchanged fact while it is still declared and allowed.
A definition is compared by a digest of what the author wrote, whether in a document or in Python.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from ._base import (KEEP, KEEP_LAST, UNKNOWN, UNKNOWN_VALUE, Change, ProfileError, Where, check_keys, check_list,
                    check_name, same, seconds, text, unique)
from ._logic import NO_DETAIL, Rule
from ._tick import Tick, WatchClock, walk
from ._timetable import Timetable, zone_of

EXPLAIN = ("on", "local", "off")
ORIGINS = ("local", "rule")          # local outranks rule (IF-SPE-OVERRIDES)


@dataclass(kw_only=True, eq=False)
class Fact:
    """One derived value: a name, exactly one rule, on_unknown (a value or keep_last; default the value unknown),
    explain (on, local or off) and reassert (the engine's period, default 60s)."""

    name: str
    rule: Rule
    on_unknown: Any = UNKNOWN_VALUE
    explain: str = "on"
    reassert: Any = "60s"
    _at: Any = field(default=None, repr=False)

    STATE = ("published", "value", "why", "detail", "changed_at")

    def __post_init__(self):
        at = self._at or Where()
        check_name(self.name, at)
        if not isinstance(self.rule, Rule):
            at.fail("a fact's rule is one of the rule classes")
        if self.explain not in EXPLAIN:
            at.at("explain").fail(f"explain is one of {', '.join(EXPLAIN)}")
        self.reassert_s = seconds(self.reassert, at.at("reassert"))
        self.published, self.value, self.why, self.detail, self.changed_at = False, None, None, None, None

    @classmethod
    def from_spec(cls, spec: Any, *, name: str):
        from ._document import fact_from_spec  # noqa: PLC0415 (the document reader is built on this class)
        return fact_from_spec(spec, Where(), name)

    def instance(self, key: str) -> Fact:
        return dataclasses.replace(self, name=f"{self.name}/{key}", rule=self.rule.instance(key))

    def evaluate(self, inputs, now, *, first_wait=None, watching=True, time_trusted=True):
        return solo_runner(self).evaluate(inputs, now, first_wait=first_wait, watching=watching,
                                          time_trusted=time_trusted)

    def step(self, tick: Tick, identity: tuple, override) -> list[Change]:
        """Judge the fact in this tick; return its changes and leave its value in the tick for the facts after it."""
        tick.begin_fact()
        judged = self.rule.judge(tick)
        value, label = override if override is not None else (judged.value, judged.label)
        hidden = value is UNKNOWN or (value is KEEP and not self.published)
        value = self._resolve(value)
        changes = []
        if not self.published or not same(value, self.value):
            self.published, self.value, self.changed_at = True, value, tick.now
            changes.append(Change(self.name, value, "state"))
        changes.extend(self._siblings(tick, identity, judged, label))
        verdict = "unknown" if hidden and self.on_unknown in (UNKNOWN_VALUE, KEEP_LAST) else "fresh"
        tick.inputs[self.name] = {"value": value, "verdict": verdict, "arrived_at": self.changed_at,
                                  "broker_age": None, "retained": False}
        return changes

    def _resolve(self, value):
        if value is KEEP:
            return self.value if self.published else self._unknown()
        return self._unknown() if value is UNKNOWN else value

    def _unknown(self):
        if self.on_unknown == KEEP_LAST:
            return self.value if self.published else UNKNOWN_VALUE
        return self.on_unknown

    def _siblings(self, tick, identity, judged, label):
        since = judged.since if judged.since is not None and label == judged.label else self.changed_at
        why = {"profile": identity[0], "version": identity[1], "rule": label, "inputs": tick.seen, "since": since}
        why.update(judged.extra or {})
        changes = []
        scope = "local" if self.explain == "local" else "default"
        if self.explain != "off" and (self.why is None or not same(why, self.why)):
            self.why = why
            changes.append(Change(f"{self.name}/_why", why, "state", scope))
        if judged.detail is not NO_DETAIL and (self.detail is None or not same(judged.detail, self.detail)):
            self.detail = judged.detail
            changes.append(Change(f"{self.name}/_detail", judged.detail, "state", scope))
        return changes

    def save(self) -> dict:
        return {"digest": fact_digest(self), "fact": {a: getattr(self, a) for a in self.STATE},
                "nodes": [n.save() for n in walk(self.rule)]}

    def fits(self, state: Any) -> bool:
        """Whether a saved entry is of the saved shape; one of this fact's own definition must hold all its state."""
        if not (isinstance(state, Mapping) and {"digest", "fact", "nodes"} <= set(state)):
            return False
        if state["digest"] != fact_digest(self):
            return True
        nodes = list(walk(self.rule))
        return (isinstance(state["fact"], Mapping) and set(self.STATE) <= set(state["fact"])
                and isinstance(state["nodes"], list) and len(nodes) == len(state["nodes"])
                and all(not n.STATE or (isinstance(s, Mapping) and set(n.STATE) <= set(s))
                        for n, s in zip(nodes, state["nodes"])))

    def restore(self, state: Mapping) -> None:
        nodes = list(walk(self.rule))
        for attr in self.STATE:
            setattr(self, attr, state["fact"][attr])
        for node, saved in zip(nodes, state["nodes"]):
            node.restore(saved)


def _is_reference(value: Any) -> bool:
    """A value entry {namespace[, default]} with a non-blank namespace and no other key names a bus value."""
    return (isinstance(value, dict) and "namespace" in value and set(value) <= {"namespace", "default"}
            and isinstance(value["namespace"], str) and bool(value["namespace"].strip()))


def references(value: Any, path: tuple = ()):
    """Every (path, name) an emit value names, at any depth."""
    if _is_reference(value):
        yield path, value["namespace"]
    elif isinstance(value, dict):
        for key, inner in value.items():
            yield from references(inner, path + (key,))
    elif isinstance(value, list):
        for i, inner in enumerate(value):
            yield from references(inner, path + (i,))


def resolve(value: Any, current) -> Any:
    """The payload of an emit: each reference replaced by that name's current value, or its default."""
    if _is_reference(value):
        return current(value["namespace"], value.get("default"))
    if isinstance(value, dict):
        return {key: resolve(inner, current) for key, inner in value.items()}
    if isinstance(value, list):
        return [resolve(inner, current) for inner in value]
    return value


@dataclass(kw_only=True, eq=False)
class Emit:
    """An event on namespace when a fact's published value changes to the `becomes` value, at most once per
    once_per; its payload is the value map (IF-SPE-EMITS)."""

    namespace: str
    on: dict
    value: Any = None
    once_per: Any = None
    _at: Any = field(default=None, repr=False)

    STATE = ("last_fired",)

    def __post_init__(self):
        at = self._at or Where()
        check_name(self.namespace, at.at("namespace"))
        check_keys(self.on, at.at("on"), self.on.keys() if isinstance(self.on, dict) else ())
        if len(self.on) != 1:
            at.at("on").fail("on names one fact: {<fact>: {becomes: <value>}}")
        (self.fact, spec), = self.on.items()
        check_keys(spec, at.at("on", self.fact), ("becomes",), ("becomes",))
        self.wanted = text(spec["becomes"])
        if self.value is not None and not isinstance(self.value, dict):
            at.at("value").fail("an emit's value is a map")
        self.every = seconds(self.once_per, at.at("once_per")) if self.once_per is not None else None
        self.last_fired = None

    def fire(self, changed: Mapping, now: float, current) -> Change | None:
        if self.fact not in changed or text(changed[self.fact]) != self.wanted:
            return None
        if self.last_fired is not None and self.every is not None and now - self.last_fired < self.every:
            return None
        self.last_fired = now
        return Change(self.namespace, resolve(self.value or {}, current), "event")


@dataclass(kw_only=True, eq=False)
class Override:
    """A declared override of one fact by one origin class: {origin, allowed, max_for, ends} (IF-SPE-OVERRIDES)."""

    fact: str
    origin: str
    allowed: list
    max_for: Any
    ends: str = "after"
    _at: Any = field(default=None, repr=False)

    def __post_init__(self):
        at = self._at or Where()
        check_name(self.fact, at)
        if self.origin == "remote":
            at.at("origin").fail("boundary-not-built: origin remote belongs to the site-boundary contract")
        if self.origin not in ORIGINS:
            at.at("origin").fail(f"origin is one of {', '.join(ORIGINS)}")
        self.allowed_text = [text(v) for v in check_list(self.allowed, at.at("allowed"))]
        self.max_s = seconds(self.max_for, at.at("max_for"))
        if self.ends != "after":
            at.at("ends").fail(f"{self.ends!r} is not an end form; version 1 has only after")


def _digest(definition: Any, *, sort_keys: bool) -> str:
    try:
        written = json.dumps(definition, sort_keys=sort_keys, default=repr)
    except (TypeError, ValueError):
        written = repr(definition)
    return hashlib.sha256(written.encode("utf-8")).hexdigest()


def fact_digest(fact) -> str:
    """The digest of a fact's definition. Key order counts: the saved state of a rule's parts follows the order they
    are written in. A timetable's zone does not: it holds no timer and is judged again at once."""
    rule = {f.name: getattr(fact.rule, f.name) for f in dataclasses.fields(fact.rule)
            if f.name not in ("name", "timezone", "_at")}
    return _digest([type(fact.rule).__name__, rule, fact.on_unknown, fact.explain, fact.reassert], sort_keys=False)


def emit_digest(emit) -> str:
    return _digest([emit.namespace, emit.on, emit.value, emit.once_per], sort_keys=True)


class Saved:
    """A saved state read whole before any of it is applied, so that a refusal restores nothing."""

    def __init__(self, state: Mapping):
        try:
            clock = state["clock"]
            self.clock = {"watched_until": clock["watched_until"], "unwatched_until": clock["unwatched_until"],
                          "counted": dict(clock["counted"])}
            self.facts = dict(state["facts"])
            self.emits = [(e["digest"], e["last_fired"]) for e in state["emits"]]
            self.overrides = {name: {origin: {"value": o["value"], "until": o["until"]} for origin, o in held.items()}
                              for name, held in state["overrides"].items()}
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ProfileError("the saved state is not of the saved shape", key="facts") from exc

    def unchanged(self, facts) -> list:
        """(fact, its saved entry) for every fact whose definition is the one the state was saved from."""
        found = []
        for fact in facts:
            if fact.name not in self.facts:
                continue
            entry = self.facts[fact.name]
            if not fact.fits(entry):
                raise ProfileError("the saved state does not fit this fact", key=fact.name)
            if entry["digest"] == fact_digest(fact):
                found.append((fact, entry))
        return found

    def counted(self, facts) -> dict:
        """The watch clock, with the counted times of the names some fact still reads."""
        read = {name for fact in facts for name in fact.rule.reads()}
        return {**self.clock, "counted": {n: t for n, t in self.clock["counted"].items() if n in read}}

    def fired(self, emits) -> list:
        """(emit, its last fired time) for every unchanged emit; equal emits are matched in their order."""
        waiting: dict[str, list] = {}
        for digest, last in self.emits:
            waiting.setdefault(digest, []).append(last)
        found = []
        for emit in emits:
            times = waiting.get(emit_digest(emit))
            if times:
                found.append((emit, times.pop(0)))
        return found

    def in_force(self, kept: set, declared: Mapping) -> dict:
        found = {}
        for name, held in self.overrides.items():
            for origin, override in held.items():
                rule = declared.get((name, origin))
                if name in kept and rule is not None and text(override["value"]) in rule.allowed_text:
                    found.setdefault(name, {})[origin] = override
        return found


class _Runner:
    """Evaluates a set of facts in dependency order and keeps what they share: the watch clock, the emits and the
    overrides in force. A Profile owns one; a bare rule or fact gets one of its own."""

    def __init__(self, facts: list[Fact], emits: list[Emit], overrides: list[Override], identity: tuple):
        self.facts, self.emits, self.identity = facts, emits, identity
        self.by_name = {f.name: f for f in facts}
        self.declared = {(o.fact, o.origin): o for o in overrides}
        graph = {f.name: [n for n in unique(f.rule.reads()) if n in self.by_name] for f in facts}
        self.order = [self.by_name[n] for n in evaluation_order([f.name for f in facts], graph)]
        self.active: dict[str, dict] = {}
        self.clock = WatchClock()

    def evaluate(self, inputs, now, **host) -> list[Change]:
        now = float(now)
        self.clock.advance(now, bool(host.get("watching", True)))
        tick = Tick(inputs, now, host, self.clock)
        steps = {f.name: f.step(tick, self.identity, self._override(f.name, now)) for f in self.order}
        changes = [c for f in self.facts for c in steps[f.name]]
        changed = {c.name: c.value for c in changes if c.name in self.by_name}

        def current(name, default):
            item = tick.inputs.get(name)
            return item.get("value") if item is not None else default

        events = [emit.fire(changed, now, current) for emit in self.emits]
        return changes + [e for e in events if e is not None]

    def _override(self, name: str, now: float):
        active = self.active.get(name, {})
        for origin in [o for o in active if active[o]["until"] <= now]:
            del active[origin]
        for origin in ORIGINS:
            if origin in active:
                return active[origin]["value"], f"override:{origin}"
        return None

    def apply_override(self, name, value, origin, length, now):
        declared = self.declared.get((name, origin))
        if declared is None:
            reason = "not-declared" if name not in {f for f, _ in self.declared} else "source-not-allowed"
            raise ProfileError(f"{reason}: no override of {name} by origin {origin!r}", key=f"overrides.{name}")
        if text(value) not in declared.allowed_text:
            raise ProfileError(f"out-of-range: {value!r} is not allowed for {name}", key=f"overrides.{name}.allowed")
        length = declared.max_s if length is None else seconds(length, Where(("max_for",)))
        if not 0 < length <= declared.max_s:
            raise ProfileError(f"out-of-range: an override of {name} lasts at most {declared.max_s} s", key="max_for")
        self.active.setdefault(name, {})[origin] = {"value": value, "until": now + length}
        return now + length

    def save(self) -> dict:
        return {"clock": self.clock.save(), "facts": {f.name: f.save() for f in self.facts},
                "emits": [{"digest": emit_digest(e), "last_fired": e.last_fired} for e in self.emits],
                "overrides": self.active}

    def restore(self, state: Mapping) -> None:
        saved = Saved(state)
        kept = saved.unchanged(self.facts)
        self.clock.restore(saved.counted(self.facts))
        for fact, entry in kept:
            fact.restore(entry)
        for emit, last_fired in saved.fired(self.emits):
            emit.last_fired = last_fired
        self.active = saved.in_force({fact.name for fact, _ in kept}, self.declared)


def evaluation_order(names: list[str], graph: Mapping) -> list[str]:
    """The names with each after the facts it reads, in declared order where there is a choice (no cycle here)."""
    order, placed, rest = [], set(), list(names)
    while rest:
        ready = [n for n in rest if all(d in placed for d in graph[n])]
        order.extend(ready)
        placed.update(ready)
        rest = [n for n in rest if n not in placed]
    return order


def find_cycle(graph: Mapping) -> list[str] | None:
    """A cycle of facts, starting at its smallest name and following the reads edges, the first name repeated."""
    colour: dict[str, int] = {}
    for root in sorted(graph):
        cycle = None if root in colour else _cycle_from(root, graph, colour)
        if cycle is not None:
            return _rotated(cycle)
    return None


def _cycle_from(root: str, graph: Mapping, colour: dict) -> list[str] | None:
    """Depth first from root (1 = on the path, 2 = done); the names of the first cycle met, in reads order."""
    colour[root], path, stack = 1, [root], [iter(graph[root])]
    while stack:
        following = next(stack[-1], None)
        if following is None:
            colour[path.pop()] = 2
            stack.pop()
        elif colour.get(following) == 1:
            return path[path.index(following):]
        elif following not in colour:
            colour[following] = 1
            path.append(following)
            stack.append(iter(graph[following]))
    return None


def _rotated(cycle: list[str]) -> list[str]:
    start = cycle.index(min(cycle))
    turned = cycle[start:] + cycle[:start]
    return turned + [turned[0]]


def solo_runner(thing) -> _Runner:
    """The runner of a bare rule or fact, made on its first evaluate() and kept with it."""
    runner = thing.__dict__.get("_solo")
    if runner is None:
        fact = thing if isinstance(thing, Fact) else Fact(name=thing.name, rule=thing)
        runner = thing.__dict__["_solo"] = _Runner([fact], [], [], (None, None))
    return runner


@dataclass(kw_only=True, eq=False)
class Profile:
    """A state profile: its facts (derive), its modes, its emits and its overrides, validated whole.

    Profile.from_yaml(text) reads a document; Profile(id=, version=, derive=[Fact, ...], ...) builds the same objects.
    A name with two owners, a cycle among facts, a timetable with no time zone, and an emit that names a fact the
    profile does not derive or a value it neither declares nor reads are refused (ProfileError)."""

    id: Any
    version: Any
    derive: list = ()
    modes: list = ()
    emits: list = ()
    overrides: list = ()
    timezone: str | None = None
    description: str = ""
    _at: Any = field(default=None, repr=False)

    def __post_init__(self):
        at = self._at or Where()
        check_name(self.id, at.at("id"))
        facts = self._facts(at)
        zone = zone_of(self.timezone, at.at("timezone")) if self.timezone is not None else None
        for fact in facts:
            if isinstance(fact.rule, Timetable) and fact.rule.zone is None:
                if zone is None:
                    at.at("timezone").fail("a profile with a timetable declares its timezone")
                fact.rule.zone = zone
        graph = {f.name: [n for n in unique(f.rule.reads()) if n in self._owners] for f in facts}
        cycle = find_cycle(graph)
        if cycle is not None:
            self._fact_at(at, cycle[0]).fail("the facts read each other in a cycle", cycle=cycle)
        self._check_emits(at, facts)
        self._check_overrides(at)
        self._runner = _Runner(facts, list(self.emits), list(self.overrides), (self.id, self.version))

    def _facts(self, at):
        facts, owners = [], {}
        for group in ("derive", "modes"):
            for fact in getattr(self, group):
                where = fact._at if isinstance(fact, Fact) and fact._at else at.at(group)
                if not isinstance(fact, Fact):
                    where.fail(f"{group} holds Fact objects")
                if fact.name in owners:
                    where.fail(f"{fact.name} has two owners: one owner per fact")
                owners[fact.name] = fact
                facts.append(fact)
        self._owners = owners
        return facts

    def _fact_at(self, at, name):
        fact = self._owners[name]
        return fact._at or at.at("derive", name)

    def _check_emits(self, at, facts):
        read = {n for f in facts for n in f.rule.reads()} | set(self._owners)
        for i, emit in enumerate(self.emits):
            where = emit._at or at.at("emits", i)
            if emit.fact not in self._owners:
                where.at("on", emit.fact).fail(f"{emit.fact} is not a fact of this profile")
            for path, name in references(emit.value):
                if name not in read:
                    where.at("value", *path).fail(f"{name} is neither declared nor read by this profile")

    def _check_overrides(self, at):
        seen = set()
        for i, override in enumerate(self.overrides):
            where = override._at or at.at("overrides", i)
            if override.fact not in self._owners:
                where.fail(f"{override.fact} is not a fact of this profile")
            if (override.fact, override.origin) in seen:
                where.at("origin").fail(f"{override.fact} already has an override of origin {override.origin}")
            seen.add((override.fact, override.origin))

    @property
    def keep_last(self) -> list[str]:
        """The facts whose author wrote on_unknown: keep_last, for the engine's profile status (REQ-SPE-KEEP-LAST-IN-STATUS)."""
        return [f.name for f in self._runner.facts if f.on_unknown == KEEP_LAST]

    @classmethod
    def from_yaml(cls, source: str) -> Profile:
        """Read a profile document with the YAML 1.2 core schema and validate it whole."""
        from ._document import profile_from_yaml  # noqa: PLC0415 (the document reader is built on this class)
        return profile_from_yaml(source)

    @classmethod
    def from_spec(cls, document: Mapping) -> Profile:
        """Build a profile from a document already parsed, {state_profile: {...}} (no line numbers)."""
        from ._document import profile_from_document  # noqa: PLC0415
        return profile_from_document(document, {})

    def evaluate(self, inputs: Mapping, now: float, *, first_wait=None, watching=True, time_trusted=True):
        """The changes of one tick, synchronously, on the injected clock `now`."""
        return self._runner.evaluate(inputs, now, first_wait=first_wait, watching=watching, time_trusted=time_trusted)

    def save_state(self) -> dict:
        """Every timer, latch, count, override, state-machine phase, recency time and last published value, as JSON
        data carrying the profile id and version and a digest of each fact's and emit's definition."""
        return json.loads(json.dumps({"profile": self.id, "version": self.version, **self._runner.save()}))

    def restore_state(self, state: Mapping) -> None:
        """Restore a state of this profile id, of this or another version, onto a new Profile: per fact, and what
        belongs to no one fact by what it belongs to (see the module's docstring)."""
        if state.get("profile") != self.id:
            raise ProfileError(f"the saved state is of {state.get('profile')!r}, not of {self.id!r}", key="profile")
        self._runner.restore(json.loads(json.dumps(state)))

    def override(self, name: str, value: Any, *, origin: str, max_for: Any = None, now: float) -> float:
        """Apply an override; it ends max_for (default the declared max_for) after `now`. Returns its end."""
        return self._runner.apply_override(name, value, origin, max_for, float(now))

    def clear_override(self, name: str, *, origin: str, now: float) -> None:
        """End an override; an override that is not in force is left as it is."""
        self._runner.active.get(name, {}).pop(origin, None)
