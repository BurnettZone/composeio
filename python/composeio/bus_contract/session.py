"""The session half of the client: connect, backoff, the held queue, retained reassert, the
heartbeat, the health state, the will and the clean stop (spec 109: REQ-BCC-CONNECT-PARAMETERS,
REQ-BCC-RECONNECT-BACKOFF, REQ-BCC-RESUBSCRIBE, REQ-BCC-HELD-QUEUE, REQ-BCC-RETAINED-REASSERT,
REQ-BCC-LWT, REQ-BCC-CLEAN-STOP, REQ-BCC-HEARTBEAT-PUBLISH, REQ-BCC-HEARTBEAT-BODY,
REQ-BCC-HEALTH-STATE; FLOW-BCC-CONNECT-* and FLOW-BCC-CLEAN-STOP-*).

`Session` is a mixin of `Client`: every method here runs inside the client's critical section
(`_critical`: its lock held; the handlers it gave work to run after the lock is released).

As built, where the spec leaves the reading open:
* The seq restarts at 1 for each run: it is reset at the stop, never at the start, so a message
  published before the first start keeps the number it was given and nothing after it repeats it.
* A publish after `stop()` and before the next `start()` is refused (`send_dropped_down`): after a
  stop no further message is sent. A stop with the link down drops what the held queue holds and
  counts each one in `send_dropped_down`.
* At every link-up the order is: the health state, a beat, the held messages (then the reassert).
  The beat timer runs on from that beat. So a receiver hears a restarted node's fall of uptime
  before a held message of its new run, which would otherwise be taken for a copy of the last
  run's (a node with no clock and seq from 1 again sends the same bytes).
* The health state (and the will) carries no expiry (NS-DEVICE-ID-HEALTH: expiry-s none).
* Nothing a send raises reaches the caller or the transport's network loop: a frame the transport
  cannot write (it raised: a number too wide for its field, say) is refused and counted in
  `send_refused_type` when it is published, and a held one is dropped and counted in
  `send_dropped_down` at the flush, never retried.
* Reassert waits, when the transport can say so (`after_subscribed`), until every retained
  message that the resubscription brought has been read; a name on which such a message from
  another client arrived (it was published while this client was away) is not reasserted.
  A name sent again since the link came up is not reasserted either."""
from __future__ import annotations

import logging
from collections import OrderedDict, deque

from .constants import LIMITS
from .envelope import epoch_ts, expiry_for, serialise

logger = logging.getLogger("composeio.bus_contract")
SEQ_MAX = 2 ** 32 - 1


class Held:
    __slots__ = ("frame", "qos", "retain", "base")

    def __init__(self, frame, qos, retain, base):
        self.frame, self.qos, self.retain, self.base = frame, qos, retain, base


class Session:
    # -- names of the client's own -------------------------------------------------------------
    @property
    def health_name(self) -> str:
        return f"_device/{self._cid}/health"

    @property
    def beat_name(self) -> str:
        return f"_device/{self._cid}/heartbeat"

    def _init_session(self) -> None:
        self._state = "stopped"
        self._held: deque = deque()
        self._reassert: "OrderedDict[str, dict]" = OrderedDict()
        self._timers: dict = {}
        self._seq = 0
        self._stopped = False
        self._reassert_pending = False
        self._link_epoch = 0
        self._sent_this_link: set = set()
        self._wait_i = 0
        self._lost = False
        self._run_id = 0
        self._started_at = None
        self._subscribed: set = set()

    # -- timers --------------------------------------------------------------------------------
    def _later(self, delay_s, fn):
        run_id = self._run_id

        def run():
            with self._critical():
                if run_id == self._run_id and self._state != "stopped":
                    fn()
        return self._clock.call_later(delay_s, run)

    def _set_timer(self, key, delay_s, fn) -> None:
        old = self._timers.pop(key, None)
        if old is not None:
            old.cancel()
        self._timers[key] = self._later(delay_s, fn)

    def _cancel_timers(self) -> None:
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()

    # -- the envelope's numbers ----------------------------------------------------------------
    def _next_seq(self) -> int:
        return self._seq + 1 if self._seq < SEQ_MAX else 1

    def _frame(self, base: dict, seq: int):
        env = dict(base)
        env["seq"] = seq
        ts = epoch_ts(self._clock.time())
        if ts is not None:
            env["ts"] = ts
        exp = None
        if env["type"] == "state" and env["ns"] != self.health_name:
            exp = env["exp"] = expiry_for(self._intervals.get(env["ns"]))
        return serialise(env, exp=exp)

    def _framed(self, base: dict, seq: int):
        """-> (frame, None), or (None, why) for an envelope that cannot be serialised."""
        try:
            return self._frame(base, seq), None
        except (TypeError, ValueError, RecursionError) as exc:
            return None, f"{base['ns']!r}: its envelope cannot be serialised ({type(exc).__name__})"

    def _link_max(self):
        declared = (self._transport.declaration() or {}).get("max-payload-bytes")
        return declared if isinstance(declared, int) else self._cfg["publish_limit_bytes"]

    # -- connect and backoff -------------------------------------------------------------------
    def _attempt(self) -> None:
        if self._state in ("stopped", "ok"):
            return
        params = {"client_id": self._cid, "keepalive": LIMITS["L-KEEPALIVE"], "clean_start": True,
                  "session_expiry": 0}
        self._transport.connect(params, self._will)

    def _retry(self) -> None:
        wait = min(LIMITS["L-BACKOFF-MIN"] * 2 ** self._wait_i, LIMITS["L-BACKOFF-MAX"])
        self._wait_i += 1
        self._set_timer("retry", wait, self._attempt)

    def _on_link(self, up: bool) -> None:
        with self._critical():
            if self._state == "stopped":
                return
            if up and self._state != "ok":
                self._link_up()
            elif not up:
                self._link_down()

    def _link_up(self) -> None:
        self._state, self._wait_i = "ok", 0
        self._link_epoch += 1
        self._sent_this_link = set()
        self._counters.bump("connects")
        self._subscribed = set()
        self._sync_filters()
        self._publish_health()
        self._beat()                        # before the held flush: a restart is seen first
        self._flush_held()
        if self._lost:
            self._reassert_when_subscribed()
        self._live.set_link(True)

    def _link_down(self) -> None:
        if self._state == "ok":
            self._state, self._lost = "down", True
            self._live.set_link(False)
        else:
            self._counters.bump("connect_failures")
        self._retry()

    # -- sending -------------------------------------------------------------------------------
    def _send_now(self, frame, qos, retain):
        """The one call of the transport's `send` -> (sent, None), or (False, why) when it raised:
        that frame cannot be written. What it raises never goes further."""
        try:
            return bool(self._transport.send(frame, qos, retain)), None
        except Exception as exc:  # noqa: BLE001 - a frame that cannot be written is refused
            logger.debug("bus_contract %s: the transport could not write %r", self._cid, frame.ns,
                         exc_info=True)
            return False, f"{type(exc).__name__}: {str(exc)[:80]}"

    def _sent(self, frame, base, retain) -> None:
        if retain and frame.ns != self.health_name:
            self._reassert[frame.ns] = base
            self._reassert.move_to_end(frame.ns)
            self._sent_this_link.add(frame.ns)

    def _emit(self, frame, qos, retain, base, holdable=True):
        """Send `frame`, or hold it while the link is down -> None, or why the transport could not
        write it (then nothing is sent or held)."""
        if self._state == "ok":
            sent, why = self._send_now(frame, qos, retain)
            if why is not None:
                return why
            if sent:
                self._sent(frame, base, retain)
                return None
        if not holdable:
            self._counters.bump("send_dropped_down", reason=f"{frame.ns!r} while the link is down")
            return None
        if len(self._held) >= LIMITS["L-HELD-MAX"]:
            shed = self._held.popleft()
            self._counters.bump("held_shed", reason=f"the held {shed.frame.ns!r}, shed for room")
        self._held.append(Held(frame, qos, retain, base))
        return None

    def _commit(self, item: Held, seq, holdable=True):
        """Hand on a numbered frame -> None when accepted (`sent` counts it), else why the
        transport could not write it: then it uses no `seq` and moves no `sent`."""
        previous, self._seq = self._seq, seq
        why = self._emit(item.frame, item.qos, item.retain, item.base, holdable)
        if why is None:
            self._counters.bump("sent")
            return None
        if self._seq == seq:
            self._seq = previous
        return f"{item.frame.ns!r}: the transport cannot write its frame ({why})"

    def _send_own(self, base: dict, qos: int, retain: bool, holdable: bool) -> bool:
        """A message of the client's own (beat, health, reassert): measured against the link, not
        the caller's publish limit."""
        seq = self._next_seq()
        frame, why = self._framed(base, seq)
        if why is None and len(frame) > self._link_max():
            self._counters.bump("send_refused_size", reason=f"{base['ns']!r} over the link's size")
            return False
        if why is None and self._state != "ok" and not holdable:
            self._counters.bump("send_dropped_down", reason=f"{base['ns']!r} while the link is down")
            return False
        why = why or self._commit(Held(frame, qos, retain, base), seq, holdable)
        if why is not None:
            self._counters.bump("send_refused_type", reason=why)
            return False
        return True

    def _flush_held(self) -> None:
        """In publish order; a send the link does not take stays first in the queue. A held frame
        the transport cannot write is dropped and counted, never retried."""
        while self._held and self._state == "ok":
            item = self._held[0]
            sent, why = self._send_now(item.frame, item.qos, item.retain)
            if why is None and not sent:
                return
            self._held.popleft()
            if why is not None:
                self._counters.bump("send_dropped_down", reason=f"the held {item.frame.ns!r}: the "
                                    f"transport cannot write its frame ({why}); dropped")
                continue
            self._sent(item.frame, item.base, item.retain)

    def _reassert_when_subscribed(self) -> None:
        """Reassert once the resubscription's retained messages have been read (a transport
        without `after_subscribed` delivers none in between, and reasserts at once)."""
        barrier = getattr(self._transport, "after_subscribed", None)
        if barrier is None:
            self._reassert_all()
            return
        self._reassert_pending = True
        epoch, run_id = self._link_epoch, self._run_id

        def reassert():
            with self._critical():
                if (epoch, run_id) == (self._link_epoch, self._run_id) and self._state == "ok":
                    self._reassert_all()
        barrier(reassert)

    def _reassert_all(self) -> None:
        self._reassert_pending = False
        waiting = {item.frame.ns for item in self._held} | self._sent_this_link
        for name, base in list(self._reassert.items()):
            if name not in waiting:
                self._send_own(base, 1, True, holdable=True)

    def _superseded(self, message) -> None:
        """Another client's live message on a name stops this client reasserting it; so does its
        retained message that the resubscription brought before the reassert (published while
        this client was away)."""
        if not message.retained and message.ns in self._reassert:
            del self._reassert[message.ns]
        elif self._reassert_pending and message.ns in self._reassert:
            del self._reassert[message.ns]

    # -- heartbeat and health ------------------------------------------------------------------
    def _beat(self) -> None:
        interval = self._cfg["heartbeat_interval_s"]
        uptime = round(self._clock.now() - self._started_at, 3)
        body = {"node": self._cid, "interval_s": interval, "uptime_s": uptime}
        base = {"ns": self.beat_name, "type": "heartbeat", "val": body, "src": self._cid,
                "scope": "global"}
        self._send_own(base, 0, False, holdable=False)
        self._set_timer("beat", interval, self._beat)

    def _publish_health(self, online=True) -> None:
        body = self._health_body(online)
        base = {"ns": self.health_name, "type": "state", "val": body, "src": self._cid,
                "scope": "global"}
        if self._state == "ok":
            self._send_own(base, 1, True, holdable=False)
        self._set_timer("health", LIMITS["L-HEALTH-PERIOD"], self._health_tick)

    def _health_tick(self) -> None:
        if self._state == "ok":
            self._publish_health()

    def _build_will(self):
        base = {"ns": self.health_name, "type": "state", "val": {"online": False},
                "src": self._cid, "scope": "global", "seq": 0}
        base.update(self._cfg["will_override"] or {})
        problem = _will_problem(base, self.health_name, self._cid)
        if problem:
            raise ValueError(f"the last will is refused: {problem}")
        frame = serialise(base, exp=base.get("exp"))
        if len(frame) > self._link_max():
            raise ValueError(f"the last will of {len(frame)} bytes does not fit the connect")
        return frame

    # -- start and stop ------------------------------------------------------------------------
    def start(self) -> None:
        """Open the session (REQ-BCC-CONNECT-PARAMETERS); returns at once."""
        with self._critical():
            if self._state != "stopped":
                return
            self._will = self._build_will()
            self._run_id += 1
            self._wait_i = 0
            self._stopped = False
            self._lost = False
            self._started_at = self._clock.now()
            self._state = "down"
            self._live.start()
            self._attempt()

    def stop(self) -> None:
        """The clean stop (REQ-BCC-CLEAN-STOP): health online false, the flush, then DISCONNECT.
        May be called from a handler: handlers never run on the transport's network loop."""
        with self._critical():
            if self._state == "stopped":
                return
            was_up = self._state == "ok"
            self._run_id += 1
            self._cancel_timers()
            if was_up:
                self._publish_health(online=False)
                self._cancel_timers()
            if self._held:
                self._counters.bump("send_dropped_down", len(self._held),
                                    reason=f"{len(self._held)} held message(s) at a stop with the "
                                    "link down")
            self._state = "stopped"
            self._stopped = True
            self._reassert_pending = False
            self._live.stop()
            self._held.clear()
            self._seq = 0                       # the next run numbers from 1 (REQ-BCC-SEQ)
        flush = getattr(self._transport, "flush", None)
        if was_up and flush is not None:
            flush(LIMITS["L-STOP-FLUSH"])
        self._transport.disconnect()
        self._outbox.close()
        if self._owns_clock:
            self._clock.close()


def _will_problem(env, health_name, client_id):
    checks = ((env.get("type") == "state", "a will is a state, never a heartbeat"),
              (env.get("ns") == health_name, f"a will is on {health_name}"),
              (isinstance(env.get("val"), dict) and env["val"].get("online") is False,
               "a will says online false"),
              (env.get("seq") == 0, "a will carries seq 0"),
              (env.get("src") == client_id, "a will carries the client id as src"),
              ("exp" not in env, "a will, as the health state, carries no expiry"))
    return next((why for ok, why in checks if not ok), None)
