"""Outage buffers: what a peer keeps while its link is down, and what it sends
when the link comes back.

The rule follows the message type (REQ-PEER-STATE-SNAPSHOT-ON-RECONNECT,
REQ-PEER-EVENT-REPLAY, REQ-PEER-EVENT-BUFFER-BOUND, REQ-PEER-EVENT-AGE-LIMIT):

  * STATE is a fact, so only its latest value matters: the buffer keeps the
    latest value of each name written while down, and sends that snapshot
    first on reconnect. No history of state is replayed.
  * An EVENT is an occurrence, so each one is held, in capture order, up to a
    cap (default 1024; past it the OLDEST is dropped and counted), and re-sent
    after the snapshot with ``data["replayed"] = True``. One held longer than
    its age limit is refused at replay and counted, not delivered late.
  * A message marked do-not-hold (``BusMessage.hold`` False) is dropped and
    counted, never held.
  * A command or a critical write is never held: the transport fails it fast
    (REQ-PEER-COMMAND-FAILS-FAST) and never hands it to a buffer.

``ReplayBuffer`` is the 0.1.5 capture-ordered buffer, kept for callers that use
it directly.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque

from composebus.peer.frame import CH_ACK, CH_CRIT

#: The default cap of an event buffer.
DEFAULT_CAP = 1024


class ReplayBuffer:
    """Capture-ordered outbound frame buffer with a bounded cap (0.1.5)."""

    def __init__(self, cap: int = DEFAULT_CAP):
        self._q: deque[dict] = deque()
        self._cap = cap
        self._lock = threading.Lock()
        self.dropped = 0

    def add(self, frame: dict) -> None:
        with self._lock:
            self._q.append(frame)
            while len(self._q) > self._cap:
                # Drop the oldest NON-critical frame; never a crit/ack.
                dropped = self._drop_oldest_noncritical()
                if not dropped:
                    break

    def drop_unheld(self) -> None:
        """Count a `hold=False` frame dropped instead of buffered."""
        with self._lock:
            self.dropped += 1

    def _drop_oldest_noncritical(self) -> bool:
        for i, f in enumerate(self._q):
            if f.get("ch") not in (CH_CRIT, CH_ACK):
                del self._q[i]
                self.dropped += 1
                return True
        return False  # all frames are critical: keep them all

    def drain(self) -> list[dict]:
        """Return buffered frames in capture order and clear the buffer."""
        with self._lock:
            frames = list(self._q)
            self._q.clear()
            return frames

    def __len__(self) -> int:
        with self._lock:
            return len(self._q)


def _check_cap(cap) -> int:
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise ValueError(f"event_buffer_cap must be an int of at least 1, got {cap!r}")
    return cap


class OutageBuffer:
    """What one side holds for one far peer while the link to it is down.

    ``hold_state(frame)`` keeps the latest state frame of its name;
    ``hold_event(frame, max_age_s)`` holds an event with the age limit that
    applies to it; ``drop_unheld(is_event)`` counts a do-not-hold message
    dropped. ``take()`` empties the buffer for the reconnect: the state
    snapshot, then the events still inside their limit, each marked replayed.
    """

    def __init__(self, cap: int = DEFAULT_CAP, *, clock=time.monotonic):
        self._cap = _check_cap(cap)
        self._clock = clock
        self._lock = threading.Lock()
        self._states: "OrderedDict[str, dict]" = OrderedDict()
        self._events: deque[tuple[dict, float, float]] = deque()
        #: Every message dropped instead of being held: events past the cap
        #: and do-not-hold messages of any type.
        self.dropped = 0
        #: Events dropped past the cap, and do-not-hold events dropped.
        self.events_dropped = 0
        #: Events refused at replay for their age.
        self.events_age_refused = 0

    @property
    def cap(self) -> int:
        return self._cap

    def hold_state(self, frame: dict) -> None:
        """Keep `frame` as the latest value of its name, replacing an earlier one."""
        ns = frame.get("ns")
        with self._lock:
            self._states.pop(ns, None)
            self._states[ns] = frame

    def hold_event(self, frame: dict, max_age_s: float) -> int:
        """Hold an event frame in capture order. Past the cap the OLDEST held
        event is dropped and counted. Returns how many were dropped."""
        dropped = 0
        with self._lock:
            self._events.append((frame, self._clock(), float(max_age_s)))
            while len(self._events) > self._cap:
                self._events.popleft()
                dropped += 1
            self.events_dropped += dropped
            self.dropped += dropped
        return dropped

    def drop_unheld(self, is_event: bool = False) -> None:
        """Count a do-not-hold message dropped instead of held."""
        with self._lock:
            self.dropped += 1
            if is_event:
                self.events_dropped += 1

    def take(self) -> tuple[list[dict], list[dict], int]:
        """Empty the buffer for a reconnect. Returns (the state snapshot in the
        order the names were last written, the held events still inside their
        age limit in capture order, each a copy with ``data["replayed"] =
        True``, and how many events were refused for their age)."""
        now = self._clock()
        with self._lock:
            states = list(self._states.values())
            held = list(self._events)
            self._states.clear()
            self._events.clear()
            events = []
            refused = 0
            for frame, held_at, max_age_s in held:
                if now - held_at > max_age_s:
                    refused += 1
                    continue
                out = dict(frame)
                data = dict(out.get("data") or {})
                data["replayed"] = True
                out["data"] = data
                events.append(out)
            self.events_age_refused += refused
        return states, events, refused

    def drain(self) -> list[dict]:
        """Empty the buffer and return every frame held, the state snapshot
        first and then the events, unmarked and with no age check."""
        with self._lock:
            frames = list(self._states.values()) + [f for f, _, _ in self._events]
            self._states.clear()
            self._events.clear()
            return frames

    def __len__(self) -> int:
        with self._lock:
            return len(self._states) + len(self._events)
