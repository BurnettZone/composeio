"""The state machine, and the latch and the ladder written in it (IF-SPE-RULE-STATE-MACHINE, IF-SPE-RULE-LATCH,
IF-SPE-RULE-LADDER; DEC-SPE-STATE-MACHINE-RULE-KIND).
"""

from __future__ import annotations

from dataclasses import field
from typing import Any, NamedTuple

from ._base import Where, check_keys, check_list, check_name, seconds
from ._logic import NO_DETAIL, Judgement, Node, Rule, _rule, parse_if


class _Move(NamedTuple):
    exit: str
    enter: str
    cond: Node | None
    after: float | None


@_rule
class StateMachine(Rule):
    """phases, first_phase and moves [{exit, enter, if} or {exit, enter, after}]. The fact is the current phase;
    at most ONE move per evaluation, the first listed from the current phase whose `if` holds or whose `after` has
    passed; a move by time enters its phase at the time it was DUE. A move whose `if` is unknown never fires and
    the moves after it are still read; a phase with no move out sticks. A phase's payload is published on
    <fact>/_detail. The current phase and the time it was entered are saved state."""

    first_phase: str
    phases: dict
    moves: list
    name: str | None = None
    expanded_from: str | None = None
    _at: Any = field(default=None, repr=False)

    KIND = "state_machine"
    SPEC_KEYS = (("first_phase", "phases", "moves"), ("first_phase", "phases", "moves"))
    STATE = ("phase", "entered")

    def __post_init__(self):
        at = self._at or Where()
        self._payloads = _phases(self.phases, at.at("phases"))
        if self.first_phase not in self._payloads:
            at.at("first_phase").fail(f"{self.first_phase!r} is not one of the phases")
        self._moves = [self._move(m, at.at("moves", i)) for i, m in enumerate(check_list(self.moves, at.at("moves")))]
        self._detailed = any(p is not None for p in self._payloads.values())
        self.phase, self.entered = None, None

    def _move(self, spec, where):
        check_keys(spec, where, ("exit", "enter", "if", "after"), ("exit", "enter"))
        for key in ("exit", "enter"):
            if spec[key] not in self._payloads:
                where.at(key).fail(f"{spec[key]!r} is not one of the phases")
        if ("if" in spec) == ("after" in spec):
            where.fail("a move has exactly one of if and after")
        if "if" in spec:
            return _Move(spec["exit"], spec["enter"], parse_if(spec["if"], where.at("if")), None)
        return _Move(spec["exit"], spec["enter"], None, seconds(spec["after"], where.at("after")))

    def reads(self):
        return [n for m in self._moves if m.cond is not None for n in m.cond.reads()]

    def children(self):
        return tuple(m.cond for m in self._moves if m.cond is not None)

    def judge(self, tick):
        results = [m.cond.test(tick) if m.cond is not None else None for m in self._moves]
        if self.phase is None:
            self.phase, self.entered = self.first_phase, tick.now
        unknown = []
        for move, result in zip(self._moves, results):
            if move.exit != self.phase:
                continue
            at = self._fires(move, result, tick.now)
            if at is not None:
                self.phase, self.entered, unknown = move.enter, at, []
                break
            if move.cond is not None and result is None:
                unknown.extend(n for n in tick.unknown_names(move.cond.reads()) if n not in unknown)
        return Judgement(self.phase, f"state_machine:{self.phase}", self._detail(), self.entered, self._extra(unknown))

    def _fires(self, move, result, now):
        if move.after is None:
            return now if result is True else None
        due = self.entered + move.after
        return due if now >= due else None

    def _detail(self):
        if not self._detailed:
            return NO_DETAIL
        payload = self._payloads[self.phase]
        return dict(payload) if payload is not None else {}

    def _extra(self, unknown):
        extra = {"unknown": unknown}
        if self.expanded_from is not None:
            extra["expanded_from"] = self.expanded_from
        return extra


def _phases(spec, where) -> dict:
    if not isinstance(spec, dict) or not spec:
        where.fail("phases is a non-empty mapping of phase names")
    payloads = {}
    for name, phase in spec.items():
        check_name(name, where.at(name))
        phase = {} if phase is None else phase
        check_keys(phase, where.at(name), ("payload",))
        payload = phase.get("payload")
        if payload is not None and not isinstance(payload, dict):
            where.at(name, "payload").fail("a payload is a map of values")
        payloads[name] = payload
    return payloads


def expand_latch(spec, where, name):
    """latch: {set: <if>, reset: <if>}: phases set and reset, first_phase reset."""
    check_keys(spec, where, ("set", "reset"), ("set", "reset"))
    parse_if(spec["set"], where.at("set"))
    parse_if(spec["reset"], where.at("reset"))
    moves = [{"exit": "reset", "enter": "set", "if": spec["set"]}, {"exit": "set", "enter": "reset", "if": spec["reset"]}]
    return StateMachine(name=name, first_phase="reset", phases={"set": {}, "reset": {}}, moves=moves,
                        expanded_from="latch")


def expand_ladder(spec, where, name):
    """ladder: {if, stages: [{phase, after, payload?}], contained}: phases idle, one per stage and
    contained; a stage is entered when its `after` since the condition began has passed, one per evaluation; the
    last stage and contained are the two terminal phases."""
    check_keys(spec, where, ("if", "stages", "contained"), ("if", "stages", "contained"))
    parse_if(spec["if"], where.at("if"))
    parse_if(spec["contained"], where.at("contained"))
    stages = _stages(spec["stages"], where.at("stages"))
    phases = {"idle": {}, "contained": {}}
    phases.update({s: ({"payload": p} if p is not None else {}) for s, _, p in stages})
    first_if = dict(spec["if"])
    if stages[0][1] > 0:
        first_if["held_for"] = stages[0][1]
    moves = [{"exit": "idle", "enter": stages[0][0], "if": first_if}]
    for (stage, after, _), (following, later, _) in zip(stages, stages[1:]):
        moves.append({"exit": stage, "enter": "contained", "if": spec["contained"]})
        moves.append({"exit": stage, "enter": following, "after": later - after})
    return StateMachine(name=name, first_phase="idle", phases=phases, moves=moves, expanded_from="ladder")


def _stages(spec, where):
    stages, last = [], 0.0
    for i, stage in enumerate(check_list(spec, where)):
        at = where.at(i)
        check_keys(stage, at, ("phase", "after", "payload"), ("phase", "after"))
        stage_name = check_name(stage["phase"], at.at("phase"))
        if stage_name in ("idle", "contained") or stage_name in [s for s, _, _ in stages]:
            at.at("phase").fail(f"{stage_name!r} is taken: a stage name is new and is neither idle nor contained")
        after = seconds(stage["after"], at.at("after"))
        if after < last:
            at.at("after").fail("the stages' after times (since the condition began) do not go down")
        stages.append((stage_name, after, stage.get("payload")))
        last = after
    return stages
