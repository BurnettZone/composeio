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
"""
from __future__ import annotations

import threading

from . import envelope
from .clock import RealClock
from .config import check_uplink_name, read_config
from .constants import DELIVERED_TYPES, LIMITS, SCOPES
from .delivery import Board, Subscription
from .envelope import Delivered, Unreadable
from .liveness import Liveness
from .names import exact_filter, name_problem, pattern_filter, pattern_prefix
from .observability import Counters
from .session import Session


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
        self._counters = Counters(self._cid, self._clock.now)
        manual, buffer = bool(cfg["manual_delivery"]), cfg["event_buffer"]
        self._bus = Board(self._counters, manual=manual, event_buffer=buffer)
        self._inner = Board(self._counters, manual=manual, event_buffer=buffer)
        tick = cfg["tick_ms"] / 1000 if cfg["tick_ms"] else None
        self._live = Liveness(emit=self._emit_verdict, schedule=self._later, now=self._clock.now,
                              tick_s=tick, probe=cfg["link_probe"])
        self._scopes: dict = {}
        self._intervals: dict = {}
        self._commands: set = set()
        self._export, self._import = set(cfg["export"]), set(cfg["import"])
        self._init_session()
        self.internal = InternalBus(self)
        self._transport.on_message(self._from_transport)
        self._transport.on_link(self._on_link)

    # -- identity and reading --------------------------------------------------------------------
    def client_id(self) -> str:
        return self._cid

    def link_state(self) -> str:
        return self._state

    def counters(self) -> dict:
        with self._lock:
            return self._counters.snapshot()

    def health(self) -> dict:
        with self._lock:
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
        with self._lock:
            return self._live.verdict(name)

    def module(self, name: str) -> "Module":
        return Module(self, name)

    # -- declarations ----------------------------------------------------------------------------
    def declare_interval(self, name: str, seconds) -> None:
        with self._lock:
            self._live.declare_interval(name, seconds)
            self._intervals[name] = float(seconds)

    def declare_node(self, name: str, node: str) -> None:
        with self._lock:
            self._live.declare_node(name, node)
            self._sync_filters()

    def declare_command(self, name: str) -> None:
        """A hook of the control spec (not yet written): recorded, no behaviour yet."""
        with self._lock:
            self._commands.add(name)

    def suspend(self, node: str, seconds) -> None:
        with self._lock:
            self._live.suspend(node, seconds)

    def set_scope(self, name: str, scope: str) -> None:
        if scope not in SCOPES:
            raise ValueError(f"scope {scope!r} is not one of {SCOPES}")
        with self._lock:
            self._scopes[name] = scope

    def export(self, name: str) -> None:
        with self._lock:
            self._export.add(check_uplink_name(name))

    def import_name(self, name: str) -> None:
        with self._lock:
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
            with self._lock:
                return self._refuse("send_refused_type", f"a retained event on {name!r}")
        return self._publish(name, {"type": "event", "evt": tag, "data": data}, to_bus=True)

    def _publish(self, name, body, *, to_bus, via=None) -> Result:
        with self._lock:
            problem = self._publish_problem(name, body)
            if problem:
                return self._refuse(*problem)
            base = {"ns": name, **body, "src": self._cid, "scope": self._scope_of(name)}
            if via is not None:
                base["arrived_via"] = via
            outward = base["scope"] != "local" and (to_bus or name in self._export)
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
        seq = self._next_seq()
        frame = self._frame(base, seq)
        if len(frame) > self._cfg["publish_limit_bytes"]:
            return self._refuse("send_refused_size", f"{base['ns']!r} of {len(frame)} bytes, over "
                                f"the publish limit of {self._cfg['publish_limit_bytes']}")
        self._seq = seq
        self._counters.bump("sent")
        state = base["type"] == "state"
        self._emit(frame, 1 if state else 0, state, base)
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
            if self._bus.remove(subscription):
                self._sync_filters()

    def _refuse_sub(self, name, handler, reason) -> Subscription:
        self._counters.bump("subscribe_refused", reason=reason)
        return Subscription(name, handler, accepted=False, reason=reason)

    def _filters(self) -> list:
        names = self._bus.names() + sorted(self._import)
        nodes = sorted(self._live.nodes_watched())
        watched = [f"_device/{n}/{k}" for n in nodes for k in ("heartbeat", "health")]
        watched += ["_bus/heartbeat"] if nodes else []
        return list(dict.fromkeys([exact_filter(n) for n in names + watched]
                                  + [pattern_filter(p) for p in self._bus.prefixes()]))

    def _sync_filters(self) -> None:
        if self._state != "ok":
            return
        wanted = self._filters()
        for gone in self._subscribed - set(wanted):
            self._transport.unsubscribe(gone)
        for new in [f for f in wanted if f not in self._subscribed]:
            self._transport.subscribe(new)
        self._subscribed = set(wanted)

    def drain(self) -> None:
        with self._lock:
            self._bus.drain()
            self._inner.drain()

    # -- receive -----------------------------------------------------------------------------------
    def _from_transport(self, topic, payload, retained=False, age_s=None) -> None:
        with self._lock:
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
            self._receive(Delivered(fields.pop("ns"), fields.pop("type"), retained=retained,
                                    age_s=age_s if retained else None,
                                    arrived_via=getattr(self._transport, "transport_id", None),
                                    **fields))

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
        leaves with its `arrived_via` (REQ-BCC-UPLINK-PROVENANCE)."""
        with self._lock:
            self._inner.offer(message)
            if message.ns not in self._export or self._scope_of(message.ns) == "local":
                return Result(True)
            base = {"ns": message.ns, "type": message.type, "src": message.src or self._cid,
                    "scope": self._scope_of(message.ns), "arrived_via": message.arrived_via}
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
        with self._client._lock:
            subscription = Subscription(name, handler)
            self._client._inner.add(subscription)
            return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        with self._client._lock:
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


def heartbeat_of(message: Delivered):
    """-> (node, seq, interval_s, online) for a beat of any of the three forms read during the
    migration (REQ-BCC-LEGACY-BEAT-READ), or None. A malformed beat is None: it is not counted."""
    device = _device_id(message.ns, "heartbeat")
    if message.type == "state" and device:
        node, interval, online = device, LIMITS["L-HEARTBEAT-INTERVAL"], True
    elif message.type == "heartbeat" and (device or message.ns == "_bus/heartbeat"):
        body = message.val if isinstance(message.val, dict) else {}
        node = body.get("node") or device or message.src
        interval, online = body.get("interval_s"), body.get("online", True)
    else:
        return None
    if online is False and node:
        return node, message.seq, interval, False
    if not node or message.seq is None or isinstance(interval, bool) or \
            not isinstance(interval, (int, float)) or not interval > 0:
        return None
    return node, message.seq, interval, True


def health_of(message: Delivered):
    device = _device_id(message.ns, "health")
    if device and message.type == "state" and isinstance(message.val, dict) and \
            isinstance(message.val.get("online"), bool):
        return device, message.val["online"]
    return None
