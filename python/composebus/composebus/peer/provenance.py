"""The actuation guard, and the provenance helpers.

An actuator must not be driven by input that reached its bus by no route the
bus's operator declared. ``ActuationGuard`` decides that for each STATE on a
protected name, from the route through which the message entered the bus
(REQ-PEER-ACTUATION-GUARD-READS-RELAYED, REQ-PEER-ACTUATION-GUARD-CROSS-HOST):

  1. ``arrived_via`` set (the bus stamped it at entry through a connector):
     accepted when the transport it names is attached to the bus and that
     transport's operator table allows the name for the session it names;
  2. else ``gw`` set: accepted when gw names a bridge attached to the bus whose
     predicate allows the name (the bus bridge comes in a later version; with
     none attached, such input is refused);
  3. else the legacy ``data["relayed"]`` mark: relayed by no declared route,
     refused;
  4. else a local publish on this bus: accepted as native.

Input that a component puts on the bus with a plain publish call takes this last
route: it counts as the host's own input, and the guard does not judge it as a
plug-in's or a transport's. That holds for input that arrives over the WebSocket
(``WSPeer``), through the MCP endpoint of a ComposeServer, and across a ComposeApp
crossover from the app's other bus. The guard does not stop it: to keep such
input from driving an actuator, do not expose that component on a bus that
carries the actuator's name.

A transport table (or a bridge predicate) that raises while the guard asks it
is a refusal with reason ``allows-error``: the guard fails closed, and records
and reports it like any other refusal.

The guard reads one immutable snapshot of the bus's attachment registry
(``bus.attachments()``) on the delivering thread, with no lock. It never reads
``via_gateway`` or ``is_relayed``. An event is not actuation and is never
guarded; a command is a STATE on a namespace declared a command.

Each refusal is recorded with its reason, counted, warned once per (namespace,
reason) and published once per pair as a ``_bus/fault`` event
(REQ-PEER-GUARD-REFUSAL-RECORD, REQ-PEER-GUARD-FAULT-EVENT). That once-only
memory belongs to the guard instance, so a new guard starts clean.

The provenance helpers ``stamp`` and ``prefixed_source`` write the 0.1.5
relayed mark and source prefix. The peer transport no longer uses them; the
CAN adapter family does until it adopts the gateway rule.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Any, Callable, NamedTuple

from composebus.transport import (  # noqa: F401  (re-exported for composeio.peer)
    BusMessage,
    MessageType,
    claim_namespace_hash,
    is_relayed,
    namespace_hash,
    pattern_matches,
    with_gateway,
)

logger = logging.getLogger("composebus.peer.provenance")

#: The reasons a guard refuses input (REQ-PEER-GUARD-REFUSAL-RECORD).
REFUSAL_UNKNOWN_TRANSPORT = "unknown-transport"
REFUSAL_SESSION_GONE = "session-gone"
REFUSAL_NOT_ALLOWED = "not-allowed"
REFUSAL_NO_ROUTE = "no-route"
REFUSAL_LEGACY_MARK = "legacy-mark"
REFUSAL_ALLOWS_ERROR = "allows-error"
REFUSAL_REASONS = (REFUSAL_UNKNOWN_TRANSPORT, REFUSAL_SESSION_GONE,
                   REFUSAL_NOT_ALLOWED, REFUSAL_NO_ROUTE, REFUSAL_LEGACY_MARK,
                   REFUSAL_ALLOWS_ERROR)

#: How many refusal records a guard keeps.
REFUSED_KEEP = 256

#: The `_bus/fault` reason of a guard's refusal (REQ-PEER-GUARD-FAULT-EVENT).
FAULT_REASON = "actuation-refused"
FAULT_NAMESPACE = "_bus/fault"
GUARD_SOURCE = "actuation-guard"


def stamp(data: dict, peer_id: str) -> dict:
    """Return a copy of ``data`` with the 0.1.5 relayed mark of ``peer_id``."""
    out = dict(data or {})
    out["relayed"] = True
    out["peer"] = peer_id
    return out


def prefixed_source(peer_id: str, original: str) -> str:
    """The 0.1.5 ``peer:<id>/`` source prefix."""
    return f"peer:{peer_id}/{original}"


class Consent(NamedTuple):
    """One consent that allows a protected name on a bus
    (REQ-PEER-GUARD-CONSENT-REPORT): ``kind`` "transport", or "bridge" for the
    bus bridge, which comes in a later version; ``id`` the bridge id or
    transport_id, ``peer_id`` the session a PeerHub's table entry names (None
    otherwise), and ``pattern`` the route form or table pattern that covers the
    name (None when the owner states none)."""

    kind: str
    id: str
    peer_id: str | None
    pattern: str | None


class RefusalRecord(NamedTuple):
    """One refused input (REQ-PEER-GUARD-REFUSAL-RECORD)."""

    namespace: str
    source: str
    arrived_via: str
    gw: str
    reason: str


def _is_wildcard(pattern: str | None) -> bool:
    return isinstance(pattern, str) and (pattern == "*" or pattern.endswith("/*"))


def _owner(allows: Callable) -> Any:
    """The transport a snapshot's `allows` belongs to (its bound instance)."""
    return getattr(allows, "__self__", None)


class ActuationGuard:
    """Guards the actuators of one bus.

    ``protect(namespace, actuate)`` registers ``actuate(namespace, value)`` for
    a name, marks the name protected on the bus, and returns the consents that
    allow it now. Each STATE delivered on a protected name is judged by route
    (see the module docstring); an accepted one calls the actuator.
    """

    def __init__(self, bus):
        self._bus = bus
        self._lock = threading.Lock()
        self._actuators: dict[str, Callable] = {}
        self._refused: deque[RefusalRecord] = deque(maxlen=REFUSED_KEEP)
        self._counts: dict[str, int] = {}
        # Pairs already warned and published: per guard instance.
        self._told: set[tuple[str, str]] = set()
        #: (namespace, value) of each input the guard let through.
        self.fired: list[tuple[str, object]] = []
        bus.on_message(self._on_msg)

    # --- the read-only record ----------------------------------------------

    @property
    def refused(self) -> list[RefusalRecord]:
        """The last 256 refusal records, oldest first (a copy)."""
        with self._lock:
            return list(self._refused)

    @property
    def refused_counts(self) -> dict[str, int]:
        """How many inputs were refused, per reason, since construction (a copy)."""
        with self._lock:
            return dict(self._counts)

    # --- registration ------------------------------------------------------

    def protect(self, namespace: str, actuate: Callable) -> list[Consent]:
        """Register ``actuate`` for ``namespace`` and mark the name protected on
        the bus. Returns, and logs at info level, every consent that allows the
        name on the bus now, read from one registry snapshot; a wildcard entry
        that covers the name is also warned, naming the entry and its owner."""
        with self._lock:
            self._actuators[namespace] = actuate
        self._bus.mark_protected(namespace)
        consents = self._consents(namespace, self._bus.attachments())
        for c in consents:
            logger.info("protected name %r on bus %r is allowed by %s %r%s, entry %r",
                        namespace, self._bus_id(), c.kind, c.id,
                        f" (session {c.peer_id!r})" if c.peer_id else "", c.pattern)
            if _is_wildcard(c.pattern):
                logger.warning(
                    "protected name %r on bus %r is covered by the wildcard entry %r "
                    "of %s %r%s; every name under it may drive this actuator",
                    namespace, self._bus_id(), c.pattern, c.kind, c.id,
                    f" (session {c.peer_id!r})" if c.peer_id else "")
        return consents

    def _consents(self, namespace: str, snapshot) -> list[Consent]:
        out: list[Consent] = []
        for bridge_id, allows in snapshot.bridges.items():
            if not allows(namespace):
                continue
            routes = snapshot.bridge_routes.get(bridge_id)
            forms = tuple(routes()) if routes is not None else ()
            covering = [f for f in forms if pattern_matches(f, namespace)]
            if covering:
                out.extend(Consent("bridge", bridge_id, None, f) for f in covering)
            else:
                out.append(Consent("bridge", bridge_id, None, None))
        for transport_id, allows in snapshot.transports.items():
            table = getattr(_owner(allows), "actuation_allow", None)
            if hasattr(table, "items"):           # a PeerHub: session peer_id -> patterns
                for peer_id, patterns in table.items():
                    out.extend(Consent("transport", transport_id, peer_id, p)
                               for p in patterns if pattern_matches(p, namespace))
            elif table is not None:
                out.extend(Consent("transport", transport_id, None, p)
                           for p in table if pattern_matches(p, namespace))
            elif allows(namespace):               # a table of its own, not exposed
                out.append(Consent("transport", transport_id, None, None))
        return out

    # --- the decision ------------------------------------------------------

    def _decide(self, msg: BusMessage, snapshot) -> str | None:
        """The refusal reason for `msg`, or None to accept it."""
        name = msg.namespace
        arrived_via = msg.arrived_via or ""
        if arrived_via:
            transport_id, sep, detail = arrived_via.partition(":")
            peer_id = detail if sep else None
            allows = snapshot.transports.get(transport_id)
            if allows is None:
                return REFUSAL_UNKNOWN_TRANSPORT      # unknown is never read as safe
            owner = _owner(allows)
            if peer_id is not None and owner is not None:
                has_session = getattr(owner, "has_session", None)
                if has_session is not None and not has_session(peer_id):
                    return REFUSAL_SESSION_GONE
            return None if allows(name, peer_id) else REFUSAL_NOT_ALLOWED
        if msg.gw:
            allows = snapshot.bridges.get(msg.gw)
            if allows is None:
                return REFUSAL_NO_ROUTE               # a forged or stale gw
            return None if allows(name) else REFUSAL_NOT_ALLOWED
        if isinstance(msg.data, dict) and msg.data.get("relayed"):
            return REFUSAL_LEGACY_MARK
        return None                                   # a local publish: native

    def _on_msg(self, msg) -> None:
        if msg.type != MessageType.STATE:
            return
        with self._lock:
            actuate = self._actuators.get(msg.namespace)
        if actuate is None:
            return
        # ONE snapshot, read on the delivering thread.
        snapshot = self._bus.attachments()
        error = None
        try:
            reason = self._decide(msg, snapshot)
        except Exception as exc:  # noqa: BLE001 - a table that raises never lets input through
            reason, error = REFUSAL_ALLOWS_ERROR, exc
        if reason is not None:
            self._refuse(msg, reason, error)
            return
        with self._lock:
            self.fired.append((msg.namespace, msg.value))
        actuate(msg.namespace, msg.value)

    def _refuse(self, msg: BusMessage, reason: str,
                error: BaseException | None = None) -> None:
        record = RefusalRecord(msg.namespace, msg.source, msg.arrived_via or "",
                               msg.gw or "", reason)
        pair = (msg.namespace, reason)
        with self._lock:
            self._refused.append(record)
            self._counts[reason] = self._counts.get(reason, 0) + 1
            first = pair not in self._told
            self._told.add(pair)
        if not first:
            return
        logger.warning(
            "actuation refused on %r (bus %r): reason %s, arrived_via %r, gw %r, "
            "source %r; later refusals of this name for this reason are counted, "
            "not logged", msg.namespace, self._bus_id(), reason, record.arrived_via,
            record.gw, msg.source, exc_info=error)
        try:
            self._bus.publish_event(FAULT_NAMESPACE, "fault", data={
                "reason": FAULT_REASON,
                "namespace": msg.namespace,
                "refusal": reason,
                "source": msg.source,
                "arrived_via": record.arrived_via,
                "gw": record.gw,
            }, source=GUARD_SOURCE)
        except Exception:  # noqa: BLE001 - reporting a refusal must not undo it
            logger.exception("publishing the actuation-refused fault for %r failed",
                             msg.namespace)

    def _bus_id(self) -> str:
        return getattr(self._bus, "bus_id", "?")

    def close(self) -> None:
        try:
            self._bus.off_message(self._on_msg)
        except Exception:
            pass


__all__ = [
    "ActuationGuard",
    "Consent",
    "RefusalRecord",
    "REFUSAL_REASONS",
    "claim_namespace_hash",
    "is_relayed",
    "namespace_hash",
    "prefixed_source",
    "stamp",
    "with_gateway",
]
