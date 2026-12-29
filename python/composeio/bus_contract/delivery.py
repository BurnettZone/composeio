"""Subscriptions and delivery to handlers (spec 109: REQ-BCC-SUBSCRIBE-EXACT,
REQ-BCC-SUBSCRIBE-PATTERN, REQ-BCC-SUBSCRIPTION-CAPACITY, REQ-BCC-DELIVERY-STATE,
REQ-BCC-DELIVERY-EVENT, REQ-BCC-INTERNAL-BUS).

A `Board` holds the subscriptions of one bus (the client's subscriptions to the bus, or its
internal bus). With manual delivery, what arrives waits until `drain()`: successive states of one
name coalesce to the latest (`coalesced` counts each value skipped) and events wait in order in a
bounded buffer per name whose oldest is shed on overflow (`events_dropped`). Without it every
handler runs at once, in arrival order."""
from __future__ import annotations

import logging
from collections import OrderedDict, deque

logger = logging.getLogger("composeio.bus_contract")


class Subscription:
    """What `subscribe` and `subscribe_pattern` return; `accepted` is False for a refusal."""

    def __init__(self, name, handler, *, prefix=None, accepted=True, reason=None):
        self.name, self.handler, self.prefix = name, handler, prefix
        self.accepted, self.reason = accepted, reason
        self.active = accepted

    def matches(self, ns: str) -> bool:
        if self.prefix is None:
            return ns == self.name
        return ns.startswith(self.prefix)

    def __bool__(self):
        return self.accepted

    def __repr__(self):
        state = "accepted" if self.accepted else f"refused: {self.reason}"
        return f"Subscription({self.name!r}, {state})"


class Board:
    def __init__(self, counters, *, manual=False, event_buffer=16):
        self._counters = counters
        self._manual, self._event_buffer = manual, event_buffer
        self._subs: list[Subscription] = []
        self._pending: "OrderedDict[str, deque]" = OrderedDict()

    @property
    def exact_count(self) -> int:
        return sum(1 for s in self._subs if s.prefix is None)

    def add(self, subscription: Subscription) -> None:
        self._subs.append(subscription)

    def remove(self, subscription: Subscription) -> bool:
        if subscription in self._subs:
            self._subs.remove(subscription)
            subscription.active = False
            return True
        return False

    def holds(self, name: str) -> bool:
        return any(s.prefix is None and s.name == name for s in self._subs)

    def names(self) -> list:
        return list(dict.fromkeys(s.name for s in self._subs if s.prefix is None))

    def prefixes(self) -> list:
        return list(dict.fromkeys(s.prefix for s in self._subs if s.prefix is not None))

    def wants(self, ns: str) -> bool:
        return any(s.matches(ns) for s in self._subs)

    def offer(self, message) -> None:
        """Hand `message` to every subscription it matches; nothing waits for a name no one holds."""
        if not self.wants(message.ns):
            return
        if not self._manual:
            self._deliver(message)
            return
        if message.type == "event":
            self._hold_event(message)
        else:
            self._hold_state(message)

    def drain(self) -> None:
        while self._pending:
            _, waiting = self._pending.popitem(last=False)
            for message in waiting:
                self._deliver(message)

    def _hold_state(self, message) -> None:
        key = "s:" + message.ns
        waiting = self._pending.get(key)
        if waiting:
            self._counters.bump("coalesced", len(waiting))
            waiting.clear()
            waiting.append(message)
            return
        self._pending[key] = deque([message])

    def _hold_event(self, message) -> None:
        key = "e:" + message.ns
        waiting = self._pending.setdefault(key, deque())
        if len(waiting) >= self._event_buffer:
            waiting.popleft()
            self._counters.bump("events_dropped", reason=f"an event on {message.ns!r} shed for room")
        waiting.append(message)

    def _deliver(self, message) -> None:
        for subscription in [s for s in self._subs if s.matches(message.ns)]:
            if not subscription.active:
                continue
            try:
                subscription.handler(message)
            except Exception:  # noqa: BLE001 - one handler never stops delivery to the next
                logger.exception("bus_contract: a handler for %r raised", message.ns)
