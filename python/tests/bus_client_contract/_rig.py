"""A fake clock and a recording in-memory transport of IF-BCC-TRANSPORT, and small helpers.

The transport and clock shapes are CHOICES (the spec names the operations only):

* clock: `now()` (monotonic seconds), `time()` (epoch seconds, or None when the clock is not known),
  `call_later(delay_s, fn)` returning a handle with `cancel()`.
* transport: `connect(params, will)`, `disconnect()`, `send(message, qos, retain)` returning True,
  `subscribe(filter)`, `unsubscribe(filter)`, `on_message(cb)` with
  `cb(topic, payload_bytes, retained, age_s)`, `on_link(cb)` with `cb(up)`, `declaration()`,
  `transport_id`.  The link result of `connect` is reported through `on_link`, from the clock.
  `message` is the envelope as a mapping, or its JSON bytes; topics are spec 01 section 6.2.1.
"""
from __future__ import annotations

import heapq
import itertools
import json
import time


class _Timer:
    def __init__(self, fn):
        self.fn = fn
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class FakeClock:
    def __init__(self, wall=None):
        self.t = 0.0
        self.wall = wall
        self._q = []
        self._n = itertools.count()

    def now(self):
        return self.t

    def time(self):
        return None if self.wall is None else self.wall + self.t

    def call_later(self, delay_s, fn):
        timer = _Timer(fn)
        heapq.heappush(self._q, (self.t + max(0.0, delay_s), next(self._n), timer))
        return timer

    def advance(self, seconds):
        """Move time on, running every due timer at its own due time, in order."""
        end = self.t + seconds
        ran = 0
        while self._q and self._q[0][0] <= end + 1e-9:
            due, _, timer = heapq.heappop(self._q)
            self.t = max(self.t, due)
            if not timer.cancelled:
                timer.fn()
                ran += 1
                assert ran < 100000, "a timer loop that never lets the clock move"
        self.t = end

    def advance_to(self, t):
        self.advance(t - self.t)


class Sent:
    def __init__(self, t, envelope, qos, retain):
        self.t, self.env, self.qos, self.retain = t, envelope, qos, retain

    def __repr__(self):
        return f"Sent(t={self.t}, qos={self.qos}, retain={self.retain}, {self.env})"


class FakeTransport:
    DECLARATION = {"max-payload-bytes": 268435455,
                   "carried-kinds": ["CK-STATE", "CK-EVENT", "CK-COMMAND", "CK-LOG", "CK-ACK"]}

    def __init__(self, clock, transport_id="fake:0"):
        self.clock = clock
        self.transport_id = transport_id
        self.refuse_next = 0
        self.refuse_all = False
        self.up = False
        self.attempts = []          # clock times of connect()
        self.sent = []
        self.filters = []
        self.disconnects = 0
        self.will = None
        self._on_message = None
        self._on_link = None

    # --- IF-BCC-TRANSPORT -------------------------------------------------
    def connect(self, params, will):
        self.attempts.append(self.clock.now())
        self.will = will
        ok = not self.refuse_all
        if ok and self.refuse_next > 0:
            self.refuse_next -= 1
            ok = False
        self.clock.call_later(0, lambda: self.set_link(ok))

    def disconnect(self):
        self.disconnects += 1
        self.up = False

    def send(self, message, qos, retain):
        if isinstance(message, (bytes, str)):
            message = json.loads(message)
        self.sent.append(Sent(self.clock.now(), dict(message), qos, retain))
        return True

    def subscribe(self, filter):
        self.filters.append(filter)

    def unsubscribe(self, filter):
        if filter in self.filters:
            self.filters.remove(filter)

    def on_message(self, callback):
        self._on_message = callback

    def on_link(self, callback):
        self._on_link = callback

    def declaration(self):
        return dict(self.DECLARATION)

    # --- the test's side --------------------------------------------------
    def set_link(self, up):
        self.up = up
        assert self._on_link is not None, "the client never registered on_link"
        self._on_link(up)

    DELIVER_KEYS = ("ns", "scope", "retained", "age_s", "raw")

    def deliver(self, envelope=None, **where):
        """`where` holds the keywords `ns`, `scope` ("global"), `retained` (False), `age_s` and `raw`."""
        unknown = set(where) - set(self.DELIVER_KEYS)
        assert not unknown, f"deliver() takes no keyword {sorted(unknown)}"
        assert self._on_message is not None, "the client never registered on_message"
        name = where.get("ns") or (envelope or {}).get("ns")
        raw = where.get("raw")
        payload = raw if raw is not None else json.dumps(envelope).encode()
        self._on_message(f"composeio/{where.get('scope', 'global')}/{name}", payload,
                         where.get("retained", False), where.get("age_s"))

    def named(self, name):
        return [s for s in self.sent if s.env.get("ns") == name]


_SEQ = itertools.count(1)


def state(ns, val, src="peer", **extra):
    env = {"ns": ns, "type": "state", "val": val, "scope": "global", "seq": next(_SEQ)}
    if src:
        env["src"] = src
    env.update(extra)
    return env


def event(ns, tag, data, src="peer"):
    return {"ns": ns, "type": "event", "evt": tag, "data": data, "src": src,
            "scope": "global", "seq": next(_SEQ)}


def beat(node, seq, interval_s=5, online=None):
    # The body rides in `val`, as today's `_bus/heartbeat` does; the spec does not say (see report).
    body = {"node": node, "interval_s": interval_s, "uptime_s": seq}
    if online is not None:
        body["online"] = online
    return {"ns": f"_device/{node}/heartbeat", "type": "heartbeat", "val": body, "src": node,
            "scope": "global", "seq": seq}


def health(node, online):
    return {"ns": f"_device/{node}/health", "type": "state", "val": {"online": online}, "src": node,
            "scope": "global", "seq": 0 if not online else next(_SEQ)}


def wait_until(predicate, timeout=10.0, step=0.02, what="the condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(step)
    assert predicate(), f"timed out after {timeout} s waiting for {what}"
