"""Subscriptions and delivery to handlers (spec 109: REQ-BCC-SUBSCRIBE-EXACT,
REQ-BCC-SUBSCRIBE-PATTERN, REQ-BCC-SUBSCRIPTION-CAPACITY, REQ-BCC-DELIVERY-STATE,
REQ-BCC-DELIVERY-EVENT, REQ-BCC-RETAINED-ON-RECEIVE, REQ-BCC-INTERNAL-BUS).

A `Board` holds the subscriptions of one bus (the client's subscriptions to the bus, or its
internal bus). With manual delivery, what arrives waits until `drain()`: successive states of one
name coalesce to the latest (`coalesced` counts each value skipped) and events wait in order in a
bounded buffer per name whose oldest is shed on overflow (`events_dropped`). Without it every
handler is handed the message in arrival order.

A board keeps the latest state of every name offered to it, so that a subscription made later is
handed the current value first (a late subscriber, REQ-BCC-RETAINED-ON-RECEIVE).

Handlers never run under the client's lock. A board POSTS each (subscription, message) to the
client's `Outbox`, in the order the client accepted them, and the outbox runs them after the lock
is released: on the thread that released it (a client on a test clock), or on the outbox's own
delivery thread (a client on the real clock), so that a slow handler never holds up a publish, a
heartbeat or the transport's network loop (REQ-BCC-HELD-QUEUE: a publish never blocks the caller).
One queue serves the whole client, so a handler that publishes on the name it is handed puts the
new value AFTER every delivery already waiting: no subscriber sees a value older than one it was
handed (REQ-BCC-DELIVERY-STATE)."""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict, deque

from composebus.tick import guarded_tick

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


class Outbox:
    """The one ordered queue of handler calls of a client.

    `post` is called with the client's lock held; `run` after it is released. With `threaded`
    False, `run` drains the queue on the calling thread, unless another thread (or an outer frame
    of this one) is draining it already, which then takes the new calls too. With `threaded` True,
    a delivery thread of the outbox's own runs them and `run` returns at once."""

    def __init__(self, *, threaded: bool, name: str = "bcc-delivery"):
        self._threaded, self._name = threaded, name
        self._queue: deque = deque()
        self._cond = threading.Condition()
        self._busy = False
        self._thread: threading.Thread | None = None
        self._closing = False

    def post(self, subscription, message) -> None:
        with self._cond:
            self._queue.append((subscription, message))
            if self._threaded:
                self._closing = False
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(target=self._work, name=self._name,
                                                    daemon=True)
                    self._thread.start()
                self._cond.notify()

    def run(self) -> None:
        if self._threaded:
            return
        with self._cond:
            if self._busy:
                return                      # the drainer that is running takes these calls too
            self._busy = True
        while True:
            with self._cond:
                if not self._queue:
                    self._busy = False
                    return
                subscription, message = self._queue.popleft()
            _call(subscription, message)

    def close(self, timeout: float = 2.0) -> None:
        """Drop what waits and end the delivery thread (a later `post` starts a new one)."""
        with self._cond:
            self._queue.clear()
            self._closing = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _work(self) -> None:
        """The delivery thread: each call through `guarded_tick`, so nothing ends the thread
        but `close()` ([CXC-SOB-TICK-SURVIVES])."""
        tick = guarded_tick(self._work_one, name="")
        while not self._closing:
            tick()

    def _work_one(self) -> None:
        with self._cond:
            if not self._queue:
                if not self._closing:
                    self._cond.wait(1.0)
                return
            subscription, message = self._queue.popleft()
        _call(subscription, message)


def _call(subscription, message) -> None:
    if not subscription.active:
        return
    try:
        subscription.handler(message)
    except Exception:  # noqa: BLE001 - one handler never stops delivery to the next
        logger.exception("bus_contract: a handler for %r raised", message.ns)


class Board:
    def __init__(self, counters, outbox: Outbox, *, now, manual=False, event_buffer=16):
        self._counters, self._outbox, self._now = counters, outbox, now
        self._manual, self._event_buffer = manual, event_buffer
        self._subs: list[Subscription] = []
        self._pending: "OrderedDict[str, deque]" = OrderedDict()
        self._targeted: deque = deque()
        self._latest: dict = {}

    @property
    def exact_count(self) -> int:
        return sum(1 for s in self._subs if s.prefix is None)

    def add(self, subscription: Subscription) -> None:
        """Add `subscription` and hand it, first, the latest state of each name it matches: a
        stored copy, marked retained, with its age now when that is known."""
        self._subs.append(subscription)
        now = self._now()
        for ns, (message, at) in list(self._latest.items()):
            if subscription.matches(ns):
                if message.retained:
                    age = None if message.age_s is None else message.age_s + (now - at)
                else:
                    age = now - at
                current = message.stored_copy(age)
                if self._manual:
                    self._targeted.append((subscription, current))
                else:
                    self._outbox.post(subscription, current)

    def forget(self, ns: str) -> None:
        """The latest state of `ns` was deleted: a later subscription is handed nothing for it."""
        self._latest.pop(ns, None)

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
        """Hand `message` to every subscription it matches; nothing waits for a name no one holds.
        A state is kept as the name's latest, for a subscription made later."""
        if message.type == "state":
            self._latest[message.ns] = (message, self._now())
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
        while self._targeted:
            self._outbox.post(*self._targeted.popleft())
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
            if subscription.active:
                self._outbox.post(subscription, message)
