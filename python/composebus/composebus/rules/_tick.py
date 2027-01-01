"""One evaluation (a tick): the inputs and host flags it was given, and the watch clock of the recency rules.

What is here: one input and its counted time, first_wait and watching, the watched span (at most the 15-minute
tolerance, on a call that says watching), what a value predicate reads, and time_trusted.
"""

from __future__ import annotations

from typing import Any, Mapping

from ._base import TOLERANCE_S, counted_time

_ABSENT = {"value": None, "verdict": "unknown"}


class WatchClock:
    """What the recency rules know of the host's watching, on the receiver's own clock (REQ-SPE-SEEN-WITHIN-BROKER-AGE).

    watched_until is the time of the last call (the end of the last span); unwatched_until is the end of the latest
    unwatched span, which is the first call's time for a clock with no saved state; counted holds each name's last
    counted time. A window [now - W, now) is watched in full when its start is not before unwatched_until.
    """

    def __init__(self):
        self.watched_until: float | None = None
        self.unwatched_until: float | None = None
        self.counted: dict[str, float] = {}

    def advance(self, now: float, watching: bool) -> None:
        last = self.watched_until
        if last is None or not watching or now - last > TOLERANCE_S:
            self.unwatched_until = now
        self.watched_until = now

    def count(self, name: str, item: Any) -> float | None:
        """Take this call's input of `name` as an arrival if it is one; return the name's last counted time."""
        arrival = counted_time(item)
        last = self.counted.get(name)
        if arrival is not None and (last is None or arrival > last):
            self.counted[name] = arrival
            return arrival
        return last

    def watched_from(self, start: float) -> bool:
        return self.unwatched_until is not None and start >= self.unwatched_until

    def save(self) -> dict:
        return {"watched_until": self.watched_until, "unwatched_until": self.unwatched_until,
                "counted": dict(self.counted)}

    def restore(self, state: Mapping) -> None:
        self.watched_until = state["watched_until"]
        self.unwatched_until = state["unwatched_until"]
        self.counted = dict(state["counted"])


class Tick:
    """The inputs of one evaluate() call, the facts derived so far in it, and what the current fact has read."""

    def __init__(self, inputs: Mapping, now: float, host: Mapping, clock: WatchClock):
        self.inputs = dict(inputs)
        self.now = float(now)
        self.first_wait = host.get("first_wait") or {}
        self.time_trusted = bool(host.get("time_trusted", True))
        self.clock = clock
        self.seen: dict[str, dict] = {}

    def begin_fact(self) -> None:
        self.seen = {}

    def read(self, name: str) -> Mapping | None:
        """The input of `name` (None when absent), recorded for the fact's _why."""
        item = self.inputs.get(name)
        if item is None:
            self.seen[name] = dict(_ABSENT)
        else:
            self.seen[name] = {"value": item.get("value"), "verdict": item.get("verdict", "fresh")}
        return item

    def known(self, name: str) -> tuple[bool, Any]:
        """(True, value) when the name has a fresh value; (False, None) when it is absent, stale, expired or not yet
        judged."""
        item = self.read(name)
        if item is None or item.get("verdict", "fresh") != "fresh":
            return False, None
        return True, item.get("value")

    def unknown_names(self, names) -> list[str]:
        return [n for n in names if self.seen.get(n, _ABSENT)["verdict"] != "fresh"]

    def waiting(self, name: str) -> bool:
        """Whether the name's own first wait is still running; a name the host does not list has none."""
        return bool(self.first_wait.get(name, False))


class Node:
    """A part of a rule. test() is its three-valued reading (True, False, None for unknown) in one tick; a node that
    keeps state names its attributes in STATE, so that the state can be saved and restored exactly."""

    STATE: tuple[str, ...] = ()

    def reads(self) -> list[str]:
        return []

    def children(self) -> tuple:
        return ()

    def test(self, tick: Tick) -> bool | None:
        raise NotImplementedError

    def save(self) -> dict | None:
        return {attr: getattr(self, attr) for attr in self.STATE} if self.STATE else None

    def restore(self, state: Mapping | None) -> None:
        for attr in self.STATE:
            setattr(self, attr, state[attr])


def walk(node: Node):
    """Every node of a rule, depth first, in a fixed order."""
    yield node
    for child in node.children():
        yield from walk(child)
