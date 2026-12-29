"""The session half of the client: connect, backoff, the held queue, retained reassert, the
heartbeat, the health state, the will and the clean stop (spec 109: REQ-BCC-CONNECT-PARAMETERS,
REQ-BCC-RECONNECT-BACKOFF, REQ-BCC-RESUBSCRIBE, REQ-BCC-HELD-QUEUE, REQ-BCC-RETAINED-REASSERT,
REQ-BCC-LWT, REQ-BCC-CLEAN-STOP, REQ-BCC-HEARTBEAT-PUBLISH, REQ-BCC-HEARTBEAT-BODY,
REQ-BCC-HEALTH-STATE; FLOW-BCC-CONNECT-* and FLOW-BCC-CLEAN-STOP-*).

`Session` is a mixin of `Client`: every method here runs with the client's lock held."""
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
        self._wait_i = 0
        self._lost = self._beating = False
        self._run_id = 0
        self._started_at = None
        self._subscribed: set = set()

    # -- timers --------------------------------------------------------------------------------
    def _later(self, delay_s, fn):
        run_id = self._run_id

        def run():
            with self._lock:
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
        if env["type"] == "state":
            exp = env["exp"] = expiry_for(self._intervals.get(env["ns"]))
        return serialise(env, exp=exp)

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
        with self._lock:
            if self._state == "stopped":
                return
            if up and self._state != "ok":
                self._link_up()
            elif not up:
                self._link_down()

    def _link_up(self) -> None:
        self._state, self._wait_i = "ok", 0
        self._counters.bump("connects")
        self._subscribed = set()
        self._sync_filters()
        self._publish_health()
        if self._lost:
            self._reassert_all()
        self._flush_held()
        self._live.set_link(True)
        if not self._beating:
            self._beating = True
            self._beat()

    def _link_down(self) -> None:
        if self._state == "ok":
            self._state, self._lost = "down", True
            self._live.set_link(False)
        else:
            self._counters.bump("connect_failures")
        self._retry()

    # -- sending -------------------------------------------------------------------------------
    def _emit(self, frame, qos, retain, base, holdable=True) -> None:
        if self._state == "ok" and self._transport.send(frame, qos, retain):
            if retain and frame.ns != self.health_name:
                self._reassert[frame.ns] = base
                self._reassert.move_to_end(frame.ns)
            return
        if not holdable:
            self._counters.bump("send_dropped_down", reason=f"{frame.ns!r} while the link is down")
            return
        if len(self._held) >= LIMITS["L-HELD-MAX"]:
            shed = self._held.popleft()
            self._counters.bump("held_shed", reason=f"the held {shed.frame.ns!r}, shed for room")
        self._held.append(Held(frame, qos, retain, base))

    def _send_own(self, base: dict, qos: int, retain: bool, holdable: bool) -> bool:
        """A message of the client's own (beat, health): measured against the link, not the
        caller's publish limit."""
        seq = self._next_seq()
        frame = self._frame(base, seq)
        if len(frame) > self._link_max():
            self._counters.bump("send_refused_size", reason=f"{base['ns']!r} over the link's size")
            return False
        if self._state != "ok" and not holdable:
            self._counters.bump("send_dropped_down", reason=f"{base['ns']!r} while the link is down")
            return False
        self._seq = seq
        self._counters.bump("sent")
        self._emit(frame, qos, retain, base, holdable)
        return True

    def _flush_held(self) -> None:
        """In publish order; a send the transport refuses stays first in the queue."""
        while self._held and self._state == "ok":
            item = self._held[0]
            if not self._transport.send(item.frame, item.qos, item.retain):
                return
            self._held.popleft()
            if item.retain:
                self._reassert[item.frame.ns] = item.base
                self._reassert.move_to_end(item.frame.ns)

    def _reassert_all(self) -> None:
        waiting = {item.frame.ns for item in self._held}
        for name, base in list(self._reassert.items()):
            if name not in waiting:
                self._send_own(base, 1, True, holdable=True)

    def _superseded(self, message) -> None:
        """Another client's live message on a name stops this client reasserting it."""
        if not message.retained and message.ns in self._reassert:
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
                "src": self._cid, "scope": "global", "seq": 0,
                "exp": LIMITS["L-RETAINED-EXPIRY-DEFAULT"]}
        base.update(self._cfg["will_override"] or {})
        problem = _will_problem(base, self.health_name, self._cid)
        if problem:
            raise ValueError(f"the last will is refused: {problem}")
        frame = serialise(base, exp=base["exp"])
        if len(frame) > self._link_max():
            raise ValueError(f"the last will of {len(frame)} bytes does not fit the connect")
        return frame

    # -- start and stop ------------------------------------------------------------------------
    def start(self) -> None:
        """Open the session (REQ-BCC-CONNECT-PARAMETERS); returns at once."""
        with self._lock:
            if self._state != "stopped":
                return
            self._will = self._build_will()
            self._run_id += 1
            self._seq, self._wait_i = 0, 0
            self._lost = self._beating = False
            self._started_at = self._clock.now()
            self._state = "down"
            self._live.start()
            self._attempt()

    def stop(self) -> None:
        """The clean stop (REQ-BCC-CLEAN-STOP): health online false, the flush, then DISCONNECT."""
        with self._lock:
            if self._state == "stopped":
                return
            was_up = self._state == "ok"
            self._run_id += 1
            self._cancel_timers()
            if was_up:
                self._publish_health(online=False)
                self._cancel_timers()
            self._state = "stopped"
            self._live.stop()
            self._held.clear()
        flush = getattr(self._transport, "flush", None)
        if was_up and flush is not None:
            flush(LIMITS["L-STOP-FLUSH"])
        self._transport.disconnect()
        if self._owns_clock:
            self._clock.close()


def _will_problem(env, health_name, client_id):
    checks = ((env.get("type") == "state", "a will is a state, never a heartbeat"),
              (env.get("ns") == health_name, f"a will is on {health_name}"),
              (isinstance(env.get("val"), dict) and env["val"].get("online") is False,
               "a will says online false"),
              (env.get("seq") == 0, "a will carries seq 0"),
              (env.get("src") == client_id, "a will carries the client id as src"))
    return next((why for ok, why in checks if not ok), None)
