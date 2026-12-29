"""The bus client of spec 109 (IF-BCC-CLIENT-SURFACE): one client id, a transport of
IF-BCC-TRANSPORT, an internal bus, liveness, counters and health.

Two buses, one rule each (the reading of REQ-BCC-OWN-ECHO, REQ-BCC-SCOPE-ON-PUBLISH and
REQ-BCC-UPLINK-EXPORT taken together):
* `publish_state` / `publish_event` / `subscribe` are THE BUS. A publish goes to the transport
  (unless its scope is local) and to the internal subscribers; a subscription is handed what the
  transport delivers, never the client's own messages.
* `client.internal` is the INTERNAL BUS of the client's modules: a publish there reaches the
  transport only when the export list names it, and a transport message reaches it only when the
  import list does. The verdict states of every judged name live on it, scope local.

Handlers never run under the client's lock (`_critical`, delivery.Outbox): the lock covers only
the client's own bookkeeping, so a slow handler never holds up a publish from another thread, a
heartbeat, or the transport's network loop.

As built, where the spec leaves the reading open:
* One delivery per message: a second copy of a message, which a broker sends once per matching
  filter and again as the retained copy on a new filter, is not delivered or counted in `received`
  again; each copy withheld is counted in `recv_duplicate`. A copy is the same `src`, `seq` and
  bytes on a name as the last message read there; a RETAINED message
  identical in `src` and bytes to the last one read on its name is a copy with or without a
  `seq`, and a live message with no `seq` is never one (two equal events are two events). What a
  client remembers of a node's messages is forgotten when the node restarts (liveness: its will,
  a beat saying `online` false, a fall of its uptime), so a new run's first message is never taken
  for a copy of the last run's. The client's broker filters are also kept from overlapping (a name
  under a pattern it holds is not subscribed exactly).
* A cleared retained value (an empty payload on a name: the broker deleted the retained message)
  removes the latest state the client keeps for that name, so a later subscriber is never handed
  a deleted value. The empty payload itself is still counted in `recv_dropped_malformed`.
* A forwarded message (`internal.forward`) is the forwarder's own publish: `src` and `seq` are
  the forwarder's (REQ-BCC-SRC-FIELD); the origin travels as provenance, `arrived_via` and
  `origin_src` (the id of the client that published it first).
* A beat is counted for its node only when the node is its sender (`node` equal to `src`, and to
  the id of `_device/<id>/heartbeat`): a relayed copy says nothing about the node.
* A heartbeat whose body is malformed (a node that is not a client id, an interval that is not a
  finite number above 0, `online` that is not true or false) is dropped and counted in
  `recv_dropped_malformed`, as is any received message whose reading raised.
"""
from __future__ import annotations

import hashlib
import logging
import math
import threading
from contextlib import contextmanager

from . import envelope
from .clock import RealClock
from .config import check_uplink_name, read_config
from .constants import DELIVERED_TYPES, LIMITS, SCOPES
from .delivery import Board, Outbox, Subscription
from .envelope import Delivered, Unreadable
from .liveness import Liveness, bounded_interval
from .names import (client_id_problem, exact_filter, name_problem, pattern_filter, pattern_prefix,
                    split_topic)
from .observability import Counters
from .session import Held, Session

logger = logging.getLogger("composeio.bus_contract")


class Result:
    """What a publish returns: `accepted`, else the `counter` and `reason` of the refusal."""

    def __init__(self, accepted, *, seq=None, counter=None, reason=None):
        self.accepted, self.seq, self.counter, self.reason = accepted, seq, counter, reason

    def __bool__(self):
        return self.accepted

    def __repr__(self):
        return "Result(accepted)" if self.accepted else f"Result(refused {self.counter}: {self.reason})"


class Client(Session):
    def __init__(self, config, *, transport=None, clock=None):
        self._cfg = cfg = read_config(config)
        self._cid = cfg["client_id"]
        self._owns_clock = clock is None
        self._clock = clock or RealClock(name=f"bcc-clock-{self._cid}")
        self._transport = transport or _mqtt_transport(cfg)
        self._lock = threading.RLock()
        self._depth = 0
        self._counters = Counters(self._cid, self._clock.now)
        manual, buffer = bool(cfg["manual_delivery"]), cfg["event_buffer"]
        # On the real clock, handlers run on a delivery thread; on a test clock, on the caller's.
        self._outbox = Outbox(threaded=isinstance(self._clock, RealClock),
                              name=f"bcc-delivery-{self._cid}")
        self._bus = Board(self._counters, self._outbox, now=self._clock.now, manual=manual,
                          event_buffer=buffer)
        self._inner = Board(self._counters, self._outbox, now=self._clock.now, manual=manual,
                            event_buffer=buffer)
        self._last_rx: dict = {}
        tick = cfg["tick_ms"] / 1000 if cfg["tick_ms"] else None
        self._live = Liveness(emit=self._emit_verdict, schedule=self._later, now=self._clock.now,
                              tick_s=tick, probe=cfg["link_probe"])
        self._live.on_restart = self._forget_rx
        self._scopes: dict = {}
        self._intervals: dict = {}
        self._commands: set = set()
        self._export, self._import = set(cfg["export"]), set(cfg["import"])
        self._init_session()
        self.internal = InternalBus(self)
        self._transport.on_message(self._from_transport)
        self._transport.on_link(self._on_link)

    @contextmanager
    def _critical(self):
        """The client's lock; the handler calls posted inside run once the outermost exit has
        released it."""
        with self._lock:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                outermost = self._depth == 0
        if outermost:
            self._outbox.run()

    # -- identity and reading --------------------------------------------------------------------
    def client_id(self) -> str:
        return self._cid

    def link_state(self) -> str:
        return self._state

    def counters(self) -> dict:
        with self._critical():
            return self._counters.snapshot()

    def health(self) -> dict:
        with self._critical():
            return self._health_body(self._state == "ok")

    def _health_body(self, online: bool) -> dict:
        body = {"online": online, "link_state": self._state,
                "publish_limit_bytes": self._cfg["publish_limit_bytes"],
                "receive_limit_bytes": self._cfg["receive_limit_bytes"],
                "subscription_capacity": self._cfg["subscription_capacity"],
                "held_queue_max": LIMITS["L-HELD-MAX"],
                "pattern_subscriptions": bool(self._cfg["pattern_subscriptions"])}
        if self._cfg["tick_ms"]:
            body["tick_ms"] = self._cfg["tick_ms"]
        suspended = self._live.suspensions()
        if suspended:
            body["suspended"] = {node: round(end, 3) for node, end in suspended.items()}
        body["counters"] = self._counters.snapshot()
        return body

    def verdict(self, name: str):
        with self._critical():
            return self._live.verdict(name)

    def module(self, name: str) -> "Module":
        return Module(self, name)

    # -- declarations ----------------------------------------------------------------------------
    def declare_interval(self, name: str, seconds) -> None:
        with self._critical():
            self._live.declare_interval(name, seconds)     # refuses one that is not finite or too big
            self._intervals[name] = float(seconds)

    def declare_node(self, name: str, node: str) -> None:
        with self._critical():
            self._live.declare_node(name, node)
            self._sync_filters()

    def declare_command(self, name: str) -> None:
        """A hook of the control spec (not yet written): recorded, no behaviour yet."""
        with self._critical():
            self._commands.add(name)

    def suspend(self, node: str, seconds) -> None:
        with self._critical():
            self._live.suspend(node, seconds)

    def set_scope(self, name: str, scope: str) -> None:
        if scope not in SCOPES:
            raise ValueError(f"scope {scope!r} is not one of {SCOPES}")
        with self._critical():
            self._scopes[name] = scope

    def export(self, name: str) -> None:
        with self._critical():
            self._export.add(check_uplink_name(name))

    def import_name(self, name: str) -> None:
        with self._critical():
            self._import.add(check_uplink_name(name))
            self._sync_filters()

    def _scope_of(self, name: str) -> str:
        """REQ-BCC-SCOPE-ON-PUBLISH: `auto` resolves to global, as a global transport exists."""
        scope = self._scopes.get(name, "global")
        return "global" if scope == "auto" else scope

    # -- publish -----------------------------------------------------------------------------------
    def publish_state(self, name: str, value) -> Result:
        return self._publish(name, {"type": "state", "val": value}, to_bus=True)

    def publish_event(self, name: str, tag: str, data, retain: bool = False) -> Result:
        if retain:
            with self._critical():
                return self._refuse("send_refused_type", f"a retained event on {name!r}")
        return self._publish(name, {"type": "event", "evt": tag, "data": data}, to_bus=True)

    def _publish(self, name, body, *, to_bus, via=None) -> Result:
        with self._critical():
            problem = self._publish_problem(name, body)
            if problem:
                return self._refuse(*problem)
            base = {"ns": name, **body, "src": self._cid, "scope": self._scope_of(name)}
            if via is not None:
                base["arrived_via"] = via
            outward = base["scope"] != "local" and (to_bus or name in self._export)
            if outward and self._stopped:
                return self._refuse("send_dropped_down", f"a publish of {name!r} after the client "
                                    "was stopped (nothing is sent after a stop)")
            result = self._outward(base) if outward else Result(True)
            if result.accepted:
                self._inner.offer(self._as_delivered(base, result.seq, via))
            return result

    def _publish_problem(self, name, body):
        problem = name_problem(name)
        if problem:
            return "send_refused_name", f"a publish of {name!r}: {problem}"
        if body["type"] == "event":
            return envelope.event_problem(body["evt"], body["data"])
        return envelope.form_problem(body["val"])

    def _outward(self, base) -> Result:
        """Number, frame and send (or hold) one message. Nothing here raises: an envelope that
        cannot be serialised, or a frame the transport cannot write, is a refusal counted in
        `send_refused_type` that uses no `seq` and moves no `sent`."""
        seq = self._next_seq()
        frame, why = self._framed(base, seq)
        if why is not None:
            return self._refuse("send_refused_type", why)
        if len(frame) > self._cfg["publish_limit_bytes"]:
            return self._refuse("send_refused_size", f"{base['ns']!r} of {len(frame)} bytes, over "
                                f"the publish limit of {self._cfg['publish_limit_bytes']}")
        state = base["type"] == "state"
        why = self._commit(Held(frame, 1 if state else 0, state, base), seq)
        if why is not None:
            return self._refuse("send_refused_type", why)
        return Result(True, seq=seq)

    def _refuse(self, counter, reason) -> Result:
        self._counters.bump(counter, reason=reason)
        return Result(False, counter=counter, reason=reason)

    def _as_delivered(self, base, seq, via=None) -> Delivered:
        return Delivered(base["ns"], base["type"], val=base.get("val"), evt=base.get("evt"),
                         data=base.get("data"), src=base["src"], scope=base["scope"], seq=seq,
                         arrived_via=via)

    def _emit_verdict(self, name, fresh, verdict, cause) -> None:
        for suffix, value in (("_fresh", fresh), ("_verdict", verdict), ("_cause", cause)):
            self._inner.offer(Delivered(f"{name}/{suffix}", "state", val=value, src=self._cid,
                                        scope="local"))

    # -- subscribe ---------------------------------------------------------------------------------
    def subscribe(self, name: str, handler) -> Subscription:
        with self._critical():
            problem = name_problem(name)
            if problem:
                return self._refuse_sub(name, handler, f"a subscription to {name!r}: {problem}")
            if self._bus.exact_count >= self._cfg["subscription_capacity"]:
                return self._refuse_sub(name, handler, f"a subscription to {name!r} over the "
                                        f"capacity of {self._cfg['subscription_capacity']}")
            subscription = Subscription(name, handler)
            self._bus.add(subscription)
            self._live.track(name)
            self._sync_filters()
            return subscription

    def subscribe_pattern(self, pattern: str, handler) -> Subscription:
        with self._critical():
            if not self._cfg["pattern_subscriptions"]:
                return self._refuse_sub(pattern, handler, f"the pattern {pattern!r}: this client "
                                        "has no pattern subscriptions")
            prefix = pattern_prefix(pattern)
            if prefix is None:
                return self._refuse_sub(pattern, handler, f"{pattern!r}, which is not `*` or "
                                        "`<prefix>/*`")
            subscription = Subscription(pattern, handler, prefix=prefix)
            self._bus.add(subscription)
            self._sync_filters()
            return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        with self._critical():
            if self._bus.remove(subscription):
                self._sync_filters()

    def _refuse_sub(self, name, handler, reason) -> Subscription:
        self._counters.bump("subscribe_refused", reason=reason)
        return Subscription(name, handler, accepted=False, reason=reason)

    def _filters(self) -> list:
        """The broker filters, none overlapping another: a pattern under a shorter one, and a name
        under a pattern, are left out (the broker would send one copy per matching filter). Only a
        node whose id is a client id is watched."""
        names = self._bus.names() + sorted(self._import)
        nodes = sorted(n for n in self._live.nodes_watched() if client_id_problem(n) is None)
        watched = [f"_device/{n}/{k}" for n in nodes for k in ("heartbeat", "health")]
        watched += ["_bus/heartbeat"] if nodes else []
        prefixes = self._bus.prefixes()
        kept = [p for p in prefixes if not any(q != p and p.startswith(q) for q in prefixes)]
        exact = [n for n in names + watched if not any(n.startswith(q) for q in kept)]
        return list(dict.fromkeys([exact_filter(n) for n in exact]
                                  + [pattern_filter(p) for p in kept]))

    def _sync_filters(self) -> None:
        """New filters first, then the ones no longer wanted: nothing goes unheard in between."""
        if self._state != "ok":
            return
        wanted = self._filters()
        for new in [f for f in wanted if f not in self._subscribed]:
            self._transport.subscribe(new)
        for gone in self._subscribed - set(wanted):
            self._transport.unsubscribe(gone)
        self._subscribed = set(wanted)

    def drain(self) -> None:
        with self._critical():
            self._bus.drain()
            self._inner.drain()

    # -- receive -----------------------------------------------------------------------------------
    def _from_transport(self, topic, payload, retained=False, age_s=None) -> None:
        with self._critical():
            if not payload:
                self._cleared(topic)
            if len(payload) > self._cfg["receive_limit_bytes"]:
                self._counters.bump("recv_dropped_size", reason=f"a payload of {len(payload)} "
                                    f"bytes, over the receive limit of "
                                    f"{self._cfg['receive_limit_bytes']}")
                return
            try:
                fields = envelope.read(topic, payload)
            except Unreadable as exc:
                self._counters.bump(exc.counter, reason=f"a received message: {exc}")
                return
            if fields["src"] == self._cid:
                return                      # its own message: never delivered, not a drop
            try:
                self._take(fields, payload, retained, age_s)
            except Exception as exc:  # noqa: BLE001 - one message never takes the client down
                logger.exception("bus_contract %s: a received message on %r raised", self._cid,
                                 fields.get("ns"))
                self._counters.bump("recv_dropped_malformed", reason=f"a received message whose "
                                    f"reading raised {type(exc).__name__}")

    def _take(self, fields, payload, retained, age_s) -> None:
        key = (fields["src"], fields.get("seq"),
               hashlib.blake2b(bytes(payload), digest_size=8).digest())
        if self._copy_of_last(fields["ns"], key, retained):
            self._counters.bump("recv_duplicate")   # withheld, never without a trace
            return                          # a second copy of a message already read
        message = Delivered(fields.pop("ns"), fields.pop("type"), retained=retained,
                            age_s=_age(age_s) if retained else None,
                            arrived_via=getattr(self._transport, "transport_id", None), **fields)
        problem = beat_problem(message)
        if problem:
            self._counters.bump("recv_dropped_malformed", reason=f"a heartbeat on "
                                f"{message.ns!r}: {problem}")
            return
        self._receive(message)              # may forget the sender's copies: it restarted
        self._last_rx[message.ns] = key

    def _copy_of_last(self, ns, key, retained) -> bool:
        """The message is the one last read on `ns` again: the same src, seq and bytes from a
        sender with a src and a seq, or a retained one identical in src and bytes."""
        if self._last_rx.get(ns) != key:
            return False
        src, seq, _ = key
        return retained or (seq is not None and bool(src))

    def _forget_rx(self, src: str) -> None:
        """Node `src` restarted (liveness tells each restart): what it sends next is a new run's,
        whatever its numbers and bytes."""
        for ns in [ns for ns, key in self._last_rx.items() if key[0] == src]:
            del self._last_rx[ns]

    def _cleared(self, topic) -> None:
        """An empty payload: the broker deleted the name's retained value, so the client no longer
        keeps a latest state for it (a later subscriber is handed nothing)."""
        _, name = split_topic(topic)
        if name is None:
            return
        self._bus.forget(name)
        if name in self._import:
            self._inner.forget(name)
        self._last_rx.pop(name, None)

    def _receive(self, message: Delivered) -> None:
        if message.type not in DELIVERED_TYPES:
            return                          # an allocated type with no owner in this client
        self._counters.bump("received")
        self._superseded(message)
        self._observe(message)
        self._bus.offer(message)
        if message.ns in self._import:
            self._inner.offer(message)

    def _observe(self, message: Delivered) -> None:
        beat = heartbeat_of(message)
        if beat is not None:
            if not message.retained:
                self._live.on_beat(*beat)
        else:
            health = health_of(message)
            if health is not None:
                self._live.on_health(*health)
        self._live.on_value(message.ns, message.src, message.retained, message.age_s)
        self._sync_filters()

    def _forward(self, message: Delivered) -> Result:
        """Re-publish a delivered message on the internal bus, keeping its marks; an exported name
        leaves as this client's own publish, with this client's `src` and `seq`
        (REQ-BCC-SRC-FIELD), carrying its `arrived_via` (REQ-BCC-UPLINK-PROVENANCE) and the id of
        the client that published it first as `origin_src`."""
        with self._critical():
            self._inner.offer(message)
            if message.ns not in self._export or self._scope_of(message.ns) == "local":
                return Result(True)
            if self._stopped:
                return self._refuse("send_dropped_down", f"a forward of {message.ns!r} after the "
                                    "client was stopped (nothing is sent after a stop)")
            base = {"ns": message.ns, "type": message.type, "src": self._cid,
                    "scope": self._scope_of(message.ns), "arrived_via": message.arrived_via}
            if message.src and message.src != self._cid:
                base["origin_src"] = message.src
            if message.type == "event":
                base.update(evt=message.evt, data=message.data)
            else:
                base["val"] = message.val
            return self._outward(base)


class InternalBus:
    """`client.internal`: the client's own bus, without a transport (REQ-BCC-INTERNAL-BUS)."""

    def __init__(self, client: Client):
        self._client = client

    def subscribe(self, name: str, handler) -> Subscription:
        with self._client._critical():
            subscription = Subscription(name, handler)
            self._client._inner.add(subscription)
            return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        with self._client._critical():
            self._client._inner.remove(subscription)

    def publish_state(self, name: str, value) -> Result:
        return self._client._publish(name, {"type": "state", "val": value}, to_bus=False)

    def publish_event(self, name: str, tag: str, data) -> Result:
        return self._client._publish(name, {"type": "event", "evt": tag, "data": data},
                                     to_bus=False)

    def forward(self, message: Delivered) -> Result:
        return self._client._forward(message)


class Module:
    """A module's handle on its client: it publishes as the client; `src` is the client id."""

    def __init__(self, client: Client, name: str):
        self.client, self.name = client, name

    def publish_state(self, name: str, value) -> Result:
        return self.client.publish_state(name, value)

    def publish_event(self, name: str, tag: str, data) -> Result:
        return self.client.publish_event(name, tag, data)

    def subscribe(self, name: str, handler) -> Subscription:
        return self.client.subscribe(name, handler)


def _mqtt_transport(cfg):
    if not cfg["broker"]:
        raise ValueError("a client with no transport needs a `broker` address")
    from .mqtt import MqttTransport
    return MqttTransport(cfg["broker"], name=cfg["client_id"])


def _device_id(ns: str, leaf: str):
    parts = ns.split("/")
    return parts[1] if len(parts) == 3 and parts[0] == "_device" and parts[2] == leaf else None


def _age(age_s):
    """A received age: a finite number of seconds, else unknown."""
    if isinstance(age_s, bool) or not isinstance(age_s, (int, float)) or not math.isfinite(age_s):
        return None
    return age_s


def _number(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def beat_problem(message: Delivered):
    """Why a heartbeat's body is malformed, or None (IF-BCC-HEARTBEAT-BODY). Only the forms read
    during the migration are judged (REQ-BCC-LEGACY-BEAT-READ)."""
    device = _device_id(message.ns, "heartbeat")
    if device and message.type == "state":
        return None if _number(message.val) else "an uptime that is not a number"
    if message.type != "heartbeat" or not (device or message.ns == "_bus/heartbeat"):
        return None
    body = message.val
    if not isinstance(body, dict):
        return "a body that is not an object"
    if "node" in body and client_id_problem(body["node"]) is not None:
        return f"a node that is not a client id ({str(body['node'])[:40]!r})"
    if "interval_s" in body and not bounded_interval(body["interval_s"]):
        return "an interval that is not a number of seconds above 0 and within the largest"
    if "uptime_s" in body and not _number(body["uptime_s"]):
        return "an uptime that is not a number"
    if "online" in body and not isinstance(body["online"], bool):
        return "an `online` that is not true or false"
    return None


def heartbeat_of(message: Delivered):
    """-> (node, seq, interval_s, online, uptime_s) for a beat of any of the three forms read
    during the migration (REQ-BCC-LEGACY-BEAT-READ), or None: a beat that is not counted. A beat
    counts for its node only when the node sent it (a relayed copy is not the node's)."""
    device = _device_id(message.ns, "heartbeat")
    if message.type == "state" and device:
        node, interval, online = device, LIMITS["L-HEARTBEAT-INTERVAL"], True
        uptime = message.val if _number(message.val) else None
    elif message.type == "heartbeat" and (device or message.ns == "_bus/heartbeat"):
        body = message.val if isinstance(message.val, dict) else {}
        node = body.get("node") or device or message.src
        interval, online = body.get("interval_s"), body.get("online", True)
        uptime = body.get("uptime_s") if _number(body.get("uptime_s")) else None
    else:
        return None
    if client_id_problem(node) is not None or (device and node != device) or \
            (message.src and node != message.src):
        return None
    if online is False:
        return node, message.seq, interval, False, uptime
    if message.seq is None or not bounded_interval(interval):
        return None
    return node, message.seq, interval, True, uptime


def health_of(message: Delivered):
    device = _device_id(message.ns, "health")
    if device and client_id_problem(device) is None and message.type == "state" and \
            isinstance(message.val, dict) and isinstance(message.val.get("online"), bool):
        return device, message.val["online"]
    return None
