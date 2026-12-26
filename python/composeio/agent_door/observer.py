"""What the door keeps of a bus: a ring per topic, the inbox, and the page of one observe.

[REQ-DOOR-OBSERVE] CMP-DOOR-OBSERVER. Every message that arrives on an attached bus from the
moment of attach is recorded in its topic's ring, bounded by count and weight (D-03, D-04); at the
per-bus cap (D-04) the OLDEST message across all the bus's rings is dropped first, counted in the
`dropped` of its ring. All of it is in memory: nothing is kept across a door restart. This module
only reads and keeps; it holds no publish handle.
"""
from __future__ import annotations

import json
import time
from collections import deque

from composeio.agent_door.config import Limits


def pattern_rule(pattern) -> str:
    """Why `pattern` is not a pattern ("" when it is). A pattern is a name, MQTT's `+` (one
    level) and `#` (the rest, last), or the bus's own `prefix/*` and `*` (the subtree, last)."""
    if not isinstance(pattern, str) or not pattern:
        return "a pattern is a non-empty string"
    parts = pattern.split("/")
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part in ("#", "*") and not last:
            return f"{part!r} stands only as the last level"
        if part != "+" and part not in ("#", "*") and ("+" in part or "#" in part or "*" in part or not part):
            return f"the level {part!r} is empty or holds a wildcard among other characters"
    return ""


def matches(pattern: str, name: str) -> bool:
    if pattern in ("#", "*"):
        return True
    want, have = pattern.split("/"), name.split("/")
    for i, part in enumerate(want):
        if part == "#":
            return True
        if part == "*":
            return len(have) > i
        if i >= len(have) or (part != "+" and part != have[i]):
            return False
    return len(want) == len(have)


def size_of(entry: dict) -> int:
    return len(json.dumps(entry, ensure_ascii=False, default=str).encode("utf-8"))


def entry_of(msg, seq: int) -> dict:
    """The record of one message, as observe returns it."""
    kind = getattr(msg.type, "value", str(msg.type))
    entry = {"seq": seq, "topic": msg.namespace, "type": kind, "src": msg.source,
             "t": round(time.time(), 3), "retained": bool(getattr(msg, "retained", False))}
    if msg.event_type or kind == "event":
        entry.update(event=msg.event_type, data=msg.data)
    else:
        entry["value"] = msg.value
    return entry


class Ring:
    def __init__(self):
        self.items: deque = deque()     # (seq, size, entry), oldest first
        self.bytes = 0
        self.dropped = 0

    def pop_oldest(self) -> int:
        _seq, size, _entry = self.items.popleft()
        self.bytes -= size
        self.dropped += 1
        return size


class Observer:
    """The rings of one bus."""

    def __init__(self, limits: Limits):
        self.limits = limits
        self.rings: dict[str, Ring] = {}
        self.engines: dict[str, str] = {}     # from `_bus/discovery`
        self._order: deque = deque()          # (seq, topic) in arrival order
        self._bytes = 0
        self._seq = 0

    def record(self, msg) -> dict:
        self._seq += 1
        entry = entry_of(msg, self._seq)
        if msg.namespace == "_bus/discovery" and isinstance((msg.data or {}).get("engines"), dict):
            self.engines.update(msg.data["engines"])
        ring = self.rings.setdefault(msg.namespace, Ring())
        size = size_of(entry)
        ring.items.append((self._seq, size, entry))
        ring.bytes += size
        self._bytes += size
        self._order.append((self._seq, msg.namespace))
        while len(ring.items) > self.limits.ring_messages or ring.bytes > self.limits.ring_bytes:
            self._bytes -= ring.pop_oldest()
        self._keep_bus_cap()
        return entry

    def _keep_bus_cap(self) -> None:
        while self._bytes > self.limits.bus_bytes and self._order:
            seq, topic = self._order.popleft()
            ring = self.rings[topic]
            if ring.items and ring.items[0][0] == seq:
                self._bytes -= ring.pop_oldest()
        live = sum(len(r.items) for r in self.rings.values())
        if len(self._order) > 4 * live + 64:       # stale order entries of ring-evicted messages
            self._order = deque(sorted((s, t) for t, r in self.rings.items() for s, _z, _e in r.items))

    @property
    def total_bytes(self) -> int:
        return self._bytes

    def entries(self, pattern: str, after: int, kinds: tuple = ()) -> tuple[list, dict]:
        """(the matching entries after `after`, oldest first; the dropped count per ring)."""
        out, dropped = [], {}
        for topic, ring in self.rings.items():
            if not matches(pattern, topic):
                continue
            if ring.dropped:
                dropped[topic] = ring.dropped
            out += [e for s, _z, e in ring.items if s > after and (not kinds or e["type"] in kinds)]
        out.sort(key=lambda e: e["seq"])
        return out, dropped


class Inbox:
    """The matches a `queue` rule selected (D-06): the oldest is dropped, and counted, when full."""

    def __init__(self, limits: Limits):
        self.limits = limits
        self.items: deque = deque()
        self.bytes = 0
        self.dropped = 0

    def add(self, entry: dict) -> None:
        size = size_of(entry)
        self.items.append((entry["seq"], size, entry))
        self.bytes += size
        while len(self.items) > self.limits.inbox_messages or self.bytes > self.limits.inbox_bytes:
            _s, gone, _e = self.items.popleft()
            self.bytes -= gone
            self.dropped += 1

    def entries(self, after: int) -> list:
        return [e for s, _z, e in self.items if s > after]


def page(entries: list, limits: Limits) -> tuple[list, bool, bool]:
    """(the page, whether entries were left out, `page_bound_exceeded`). At most D-05 entries
    and bytes; one entry larger than the byte bound is returned ALONE, whole and never cut, and
    flagged `page_bound_exceeded`."""
    out, used = [], 0
    for entry in entries:
        size = size_of(entry)
        if out and (len(out) >= limits.call_messages or used + size > limits.call_bytes):
            return out, True, False
        out.append(entry)
        used += size
        if size > limits.call_bytes:
            return out, len(out) < len(entries), True
    return out, False, False
