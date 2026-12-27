"""The ONE unified Transport-emitter contract ([BPR-TRANSPORT-CONTRACT]).

There are not two forked emitters and not one monolith — there is ONE
``Transport`` waist and THREE declared knobs that place any given emitter on a
thin-to-fat spectrum:

  * **QoS / reliability** — ``QoS.CRITICAL_ACK`` (propagate-or-explicit-degrade,
    the correctness bar [BPR-CRITICAL-ACK]) at the reliable pole, vs
    ``QoS.FIRE_AND_FORGET`` (best-effort, no ack machinery) at the cheap pole.
  * **directionality** — ``Directionality.BIDIRECTIONAL`` (a bridge: ComposeBus
    <-> another bus substrate) vs ``Directionality.EGRESS`` (one-way: ComposeBus
    -> a non-bus sink).
  * **far-side type** — ``FarSide.FULL_PEER`` (another ComposeBus, full
    fidelity) / ``FarSide.MAPPED_DEVICE_BUS`` (CAN — semantics mapped or
    synthesized-or-degraded) / ``FarSide.DUMB_SINK`` (a POST endpoint, a
    telemetry collector — no bus semantics on the far side).

The two poles this contract unifies:

  * the **BRIDGE** pole — the FAT peer (``PeerHub`` / ``PeerLink`` [full peer],
    ``CanBridge`` [mapped device bus]): bidirectional, critical-ack, with
    handshake + subscription-scoped mirror + capture/replay. The CAN bridge
    (Slice B) is the first real test of this pole.
  * the **EGRESS** pole — the THIN adaptor (``HttpRelayTransport``): a
    fire-and-forget outbound POST to a dumb sink. Telemetry is the exemplar.

The unification is the INTERFACE; the implementations stay honestly
thin-vs-fat. The narrow-waist rule ([DX-NARROW-WAIST]) plus
cheapest-node-that-fully-owns-the-behavior means we do NOT force trivial
telemetry through the peer's handshake/mirror/ack machinery — the egress pole
declares ``QoS.FIRE_AND_FORGET`` and lowers to the SAME ``Transport`` waist
(``send`` / ``subscribe_all`` / ``start`` / ``stop`` / ``is_connected``) that
the bridge pole does.

This module adds NO new invariant that contradicts ``bus-peer-relay.lts`` §2 —
it REFINES/UNIFIES the existing peer shape. The critical-ack protocol
([AMEND:BP-ACK]) and the bus protocol ([SPEC:CIO-BUS-PROTOCOL]) are REUSED, not
restated: this module only declares WHERE on the spectrum an emitter sits.
"""

from __future__ import annotations

import dataclasses
import math
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional, Protocol, runtime_checkable


class QoS(Enum):
    """Reliability knob — the delivery guarantee an emitter offers."""

    FIRE_AND_FORGET = "fire_and_forget"
    """Best-effort; no ack, no retry, no delivery truth. The egress pole. A
    ``pri: critical`` message carries no extra weight here — the emitter never
    opens an ack-pending entry and never invokes the ack machinery."""

    CRITICAL_ACK = "critical_ack"
    """Propagate-or-explicit-degrade for ``pri: critical`` traffic
    ([BPR-CRITICAL-ACK]): the emitter forwards the critical frame + its
    returning ack transparently and NEVER synthesizes an ``ok`` — the origin's
    ack-pending table is the single source of delivery truth. The bridge pole."""


class Directionality(Enum):
    """Directionality knob — which way bus state flows across the seam."""

    EGRESS = "egress"
    """One-way: ComposeBus -> a non-bus sink. No inbound path; the far side
    never publishes back onto the bus."""

    BIDIRECTIONAL = "bidirectional"
    """Two-way: ComposeBus <-> another bus substrate. Reads and writes both
    ride the seam ([SCEN-BPR-A-BIDIR])."""


class FarSide(Enum):
    """Far-side-type knob — what lives on the other end of the seam and how much
    bus semantics it natively carries."""

    FULL_PEER = "full_peer"
    """Another ComposeBus — full fidelity (QoS/retained/critical-ack preserved
    1:1). MQTT<->MQTT segment relay ([BPR-A-SEGMENT])."""

    MAPPED_DEVICE_BUS = "mapped_device_bus"
    """A physical/device bus (CAN) — no native QoS/retained/LWT; the bridge maps
    namespaces to arbitration IDs and synthesizes-or-degrades the missing
    semantics ([BPR-B-CANMAP], [BPR-B-SYNTH])."""

    DUMB_SINK = "dumb_sink"
    """A non-bus endpoint — a telemetry collector, a monitoring POST target. No
    bus semantics on the far side; nothing to preserve, nothing to ack."""


# --------------------------------------------------------------------------- #
# THE LINK DECLARATION (composebus 0.1.6, [SPEC:BUS-GATEWAY-IDENTITY]
# IF-LINK-DECLARATION). What a link carries, declared by its transport. Every
# field is None = UNKNOWN by default, and unknown is never read as perfect.
# --------------------------------------------------------------------------- #

#: The kinds a link may carry or replay. `media` is declared only by a media
#: lane (spec 108: `composebus.media`'s in-process lane, composeio's MQTT lane),
#: never by a bus transport, so a media route over a bus link is refused.
LINK_KINDS = frozenset({"state", "event", "command", "log", "ack", "media"})

_LINK_FLAG_FIELDS = (
    "ordered", "lossy", "retains_state", "carries_identity", "carries_source",
    "carries_seq", "carries_present_at", "rate_limited", "carries_gw",
    "clock_shared",
)
_LINK_RATE_FIELDS = (
    "max_send_msgs_per_s", "max_receive_msgs_per_s", "typical_latency_ms",
    "max_hold_s", "media_bytes_per_s",
)
_LINK_KIND_FIELDS = ("replays_after_outage", "carried_kinds")

#: guarantees(name): the favourable value of each flag it answers for
#: ([REQ-LINK-DECLARATION-UNKNOWN-VALUE]). replays_after_outage is answered by
#: membership of `kind`; any other name raises ValueError.
_FAVOURABLE = {
    "ordered": True,
    "lossy": False,
    "retains_state": True,
    "carries_identity": True,
    "carries_source": True,
    "carries_seq": True,
    "carries_gw": True,
    "clock_shared": True,
}


def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _check_payload_field(mpb) -> None:
    """max_payload_bytes: None, or an int (not a bool, not a float, even a
    whole one) of at least 1; else ValueError naming the field
    (REQ-LINK-DECLARATION-VALUE-RANGE)."""
    if mpb is None:
        return
    if isinstance(mpb, bool) or not isinstance(mpb, int):
        raise ValueError(
            f"max_payload_bytes must be an int (not a bool or a float), "
            f"got {mpb!r}")
    if mpb < 1:
        raise ValueError(
            f"max_payload_bytes must be at least 1, got {mpb!r}")


def _check_rate_field(name: str, v) -> None:
    """A rate, latency or hold field: None, or a finite number (not a bool)
    that is not negative; else ValueError naming the field."""
    if v is None:
        return
    if not _is_finite_number(v):
        raise ValueError(
            f"{name} must be a finite number (not a bool), got {v!r}")
    if v < 0:
        raise ValueError(f"{name} must not be negative, got {v!r}")


def _kind_set_field(name: str, v) -> frozenset:
    """A kind-set field given as a set, frozenset, list or tuple of kinds,
    as a frozenset; anything else, or a name that is not in LINK_KINDS, raises
    ValueError naming the field."""
    if isinstance(v, str) or not isinstance(
            v, (set, frozenset, list, tuple)):
        raise ValueError(
            f"{name} must be a set of kinds {sorted(LINK_KINDS)}, "
            f"got {v!r}")
    kinds = frozenset(v)
    bad = sorted(str(k) for k in kinds if k not in LINK_KINDS)
    if bad:
        raise ValueError(
            f"{name} holds {bad}, which is not a kind; the kinds are "
            f"{sorted(LINK_KINDS)}")
    return kinds


@dataclass(frozen=True)
class LinkDeclaration:
    """What a link carries, from the declaring transport's view
    ([REQ-LINK-DECLARATION-FIELDS]). 18 fields, each None (unknown) by default.
    The 18th, ``media_bytes_per_s`` (spec 108, IF-MEDIA-LINK-DECLARATION), is the bytes a
    second of media frames the link carries: finite and not negative when set, 0 meaning the
    link carries no media bytes; a media lane sheds frames over it
    (REQ-MEDIA-OVER-BUDGET-AND-OVERSIZE).

    Refused at construction with ValueError naming the field
    ([REQ-LINK-DECLARATION-VALUE-RANGE]): a max_payload_bytes that is not an int or is below 1; a
    negative rate, latency or hold; a bool, NaN or infinity in a numeric field;
    a flag that is neither None nor a bool; a kind set holding a name that is
    not a kind. A rate of 0 is allowed (that direction is unsupported).
    """

    max_payload_bytes: Optional[int] = None
    max_send_msgs_per_s: Optional[float] = None
    max_receive_msgs_per_s: Optional[float] = None
    ordered: Optional[bool] = None
    lossy: Optional[bool] = None
    retains_state: Optional[bool] = None
    typical_latency_ms: Optional[float] = None
    carries_identity: Optional[bool] = None
    carries_source: Optional[bool] = None
    carries_seq: Optional[bool] = None
    carries_present_at: Optional[bool] = None
    rate_limited: Optional[bool] = None
    replays_after_outage: Optional[frozenset] = None
    carried_kinds: Optional[frozenset] = None
    max_hold_s: Optional[float] = None
    carries_gw: Optional[bool] = None
    clock_shared: Optional[bool] = None
    media_bytes_per_s: Optional[float] = None

    def __post_init__(self) -> None:
        _check_payload_field(self.max_payload_bytes)
        for name in _LINK_RATE_FIELDS:
            _check_rate_field(name, getattr(self, name))
        for name in _LINK_FLAG_FIELDS:
            v = getattr(self, name)
            if v is not None and not isinstance(v, bool):
                raise ValueError(
                    f"{name} must be True, False or None (unknown), got {v!r}")
        for name in _LINK_KIND_FIELDS:
            v = getattr(self, name)
            if v is not None:
                object.__setattr__(self, name, _kind_set_field(name, v))

    def unknown_fields(self) -> tuple:
        """The names of the fields that are None (unknown), in field order."""
        return tuple(f.name for f in dataclasses.fields(self)
                     if getattr(self, f.name) is None)

    def guarantees(self, name: str, kind: Optional[str] = None) -> bool:
        """True only for the favourable value ([REQ-LINK-DECLARATION-UNKNOWN-
        VALUE]): ordered, retains_state, carries_identity, carries_source,
        carries_seq, carries_gw and clock_shared True; lossy False; and for
        replays_after_outage, `kind` in its set. None (unknown) is False. Any
        other name raises ValueError."""
        if name == "replays_after_outage":
            kinds = self.replays_after_outage
            return kinds is not None and kind in kinds
        if name not in _FAVOURABLE:
            raise ValueError(
                f"guarantees() does not answer for {name!r}; it answers for "
                f"{sorted([*_FAVOURABLE, 'replays_after_outage'])}")
        value = getattr(self, name)
        return value is not None and value is _FAVOURABLE[name]


#: The in-process link, between two buses in one process ([LINK-IN-PROCESS]):
#: no size limit (sys.maxsize), retains state, imposes no send rate, and the
#: republish keeps gw, source and seq. Every other value is unknown.
LINK_IN_PROCESS = LinkDeclaration(
    max_payload_bytes=sys.maxsize,
    retains_state=True,
    carries_identity=True,
    carries_source=True,
    carries_seq=True,
    carries_gw=True,
    rate_limited=False,
    carried_kinds=frozenset({"state", "event", "command", "log", "ack"}),
)

#: The time relation between a sender's clock and its receiver's, which a
#: link's clock_shared expresses: True is "shared"; False or None is
#: "independent" ([REQ-LINK-DECLARATION-CLOCK-SHARED]). A receiver is given it
#: as an input and never reads it from a sender.
TIME_RELATIONS = ("shared", "independent")


def time_relation_of(link: Optional[LinkDeclaration]) -> str:
    """The TIME_RELATIONS value a link declares: "shared" only when its
    clock_shared is True."""
    if link is not None and getattr(link, "clock_shared", None) is True:
        return "shared"
    return "independent"


def apply_link_time_relation(msg, link):
    """Apply a link's time relation to a message ARRIVING over it, on the
    receiving transport's arrival path, before it hands the message to its bus
    ([REQ-LINK-DECLARATION-CLOCK-SHARED], [REQ-LINK-DECLARATION-CLOCK-SHARED]).

    Returns `(msg without present_at, True)` when the link's clock_shared is
    not True and the message had a present_at; otherwise `(msg, False)`
    unchanged. The caller counts `present_at_degraded` on True. The input
    message is never written."""
    if getattr(msg, "present_at", None) is None:
        return msg, False
    if time_relation_of(link) == "shared":
        return msg, False
    import copy as _copy
    out = _copy.copy(msg)
    out.present_at = None
    return out, True


@dataclass(frozen=True)
class TransportProfile:
    """The three knobs, declared. An emitter exposes its profile so the platform
    (and tests) can read WHERE on the thin-to-fat spectrum it sits WITHOUT
    reaching into its implementation.

    Invariant coupling the knobs (the honest thin-vs-fat rule): a
    ``FIRE_AND_FORGET`` emitter MUST be an egress-to-dumb-sink adaptor — it has
    no far-side bus to ack against and no inbound path. ``CRITICAL_ACK`` is
    reserved for a bidirectional bridge whose far side can actually acknowledge
    (a peer bus) or against which an ack can be synthesized-or-degraded from real
    evidence (a device bus). This is validated in ``__post_init__`` so a
    mis-declared profile is a construction error, not a latent runtime fault.
    """

    qos: QoS
    directionality: Directionality
    far_side: FarSide
    #: What the link carries (composebus 0.1.6, [REQ-LINK-DECLARATION-FIELDS]),
    #: or None: undeclared, read as every field unknown (`link_declaration`).
    link: Optional[LinkDeclaration] = None

    def __post_init__(self) -> None:
        if self.qos is QoS.CRITICAL_ACK and self.directionality is Directionality.EGRESS:
            raise ValueError(
                "critical-ack requires a bidirectional bridge: a one-way egress "
                "emitter has no return path to carry an ack, so it cannot honor "
                "[BPR-CRITICAL-ACK] — declare QoS.FIRE_AND_FORGET for egress")
        if self.qos is QoS.CRITICAL_ACK and self.far_side is FarSide.DUMB_SINK:
            raise ValueError(
                "critical-ack requires a far side that can acknowledge (a peer "
                "bus) or against which an ack can be synthesized-or-degraded (a "
                "device bus); a dumb sink cannot ack — declare "
                "QoS.FIRE_AND_FORGET")

    # --- read-the-spectrum helpers ----------------------------------------

    @property
    def is_bridge(self) -> bool:
        """A bridge: bidirectional onto another bus substrate (the fat pole)."""
        return self.directionality is Directionality.BIDIRECTIONAL

    @property
    def is_egress(self) -> bool:
        """An egress: one-way onto a non-bus sink (the thin pole)."""
        return self.directionality is Directionality.EGRESS

    @property
    def preserves_critical_ack(self) -> bool:
        """True iff this emitter carries [BPR-CRITICAL-ACK] end-to-end. When
        False the emitter is fire-and-forget and MUST NOT be routed
        ``pri: critical`` traffic that expects a delivery guarantee."""
        return self.qos is QoS.CRITICAL_ACK

    # --- pole constructors (the two exemplars) ----------------------------

    @classmethod
    def egress(cls, far_side: FarSide = FarSide.DUMB_SINK,
               link: Optional[LinkDeclaration] = None) -> "TransportProfile":
        """The EGRESS pole — fire-and-forget, one-way. Telemetry is the
        exemplar (``far_side=DUMB_SINK``)."""
        return cls(qos=QoS.FIRE_AND_FORGET,
                   directionality=Directionality.EGRESS,
                   far_side=far_side, link=link)

    @classmethod
    def bridge(cls, far_side: FarSide = FarSide.FULL_PEER,
               link: Optional[LinkDeclaration] = None) -> "TransportProfile":
        """The BRIDGE pole — critical-ack, bidirectional. A full peer
        (``FULL_PEER``) or a mapped device bus (``MAPPED_DEVICE_BUS``, CAN)."""
        return cls(qos=QoS.CRITICAL_ACK,
                   directionality=Directionality.BIDIRECTIONAL,
                   far_side=far_side, link=link)


def link_declaration(transport) -> LinkDeclaration:
    """The transport's declared LinkDeclaration (`profile.link`), or one with
    every field None when it declares none ([REQ-LINK-DECLARATION-UNKNOWN-
    VALUE])."""
    profile = getattr(transport, "profile", None)
    link = getattr(profile, "link", None)
    return link if isinstance(link, LinkDeclaration) else LinkDeclaration()


# --------------------------------------------------------------------------- #
# THE CAN GATEWAY RULES (IF-CAN-GATEWAY-RULES). The C++ firmware, when it
# carries a relay, must match the same rules.
# --------------------------------------------------------------------------- #

#: Node ids 12 to 15 are the gateway range ([REQ-CAN-GATEWAY-ID-RANGE]).
GATEWAY_NODE_ID_MIN = 12
GATEWAY_NODE_ID_MAX = 15


def require_gateway_node_id(node_id: int, backend: str, gateway: bool) -> None:
    """Refuse a gateway whose node id is outside 12 to 15 on a real backend,
    node id 0 included ([REQ-CAN-NODE-ID-ZERO], [REQ-CAN-GATEWAY-ID-RANGE]).

    An ordinary node (gateway False) never raises: 0 is the documented default
    of an unallocated ordinary node. On the "loopback" backend nothing raises,
    so tests need no hardware."""
    if not gateway or backend == "loopback":
        return None
    if (isinstance(node_id, bool) or not isinstance(node_id, int)
            or not GATEWAY_NODE_ID_MIN <= node_id <= GATEWAY_NODE_ID_MAX):
        raise ValueError(
            f"a CAN gateway on backend {backend!r} must take a node id in the "
            f"gateway range {GATEWAY_NODE_ID_MIN} to {GATEWAY_NODE_ID_MAX}, "
            f"got {node_id!r}")
    return None


def prefixes_allowed(link: Optional[LinkDeclaration]) -> bool:
    """False when the link's max_payload_bytes is 8 or less or None (unknown),
    True otherwise ([REQ-CAN-PREFIX-ON-NARROW-LINK])."""
    mpb = getattr(link, "max_payload_bytes", None)
    return mpb is not None and mpb > 8


def check_state_size(payload_length: int,
                     link: Optional[LinkDeclaration]) -> bool:
    """False when the link declares max_payload_bytes and `payload_length`
    (the message's size in the link's own encoding, `Transport.encoded_size`)
    is above it ([REQ-CAN-OVERSIZE-STATE])."""
    mpb = getattr(link, "max_payload_bytes", None)
    return mpb is None or payload_length <= mpb


@runtime_checkable
class TransportContract(Protocol):
    """The unified Transport-emitter contract: the minimal method waist BOTH
    poles satisfy, PLUS a declared ``profile``.

    Runtime-checkable so a test can assert ``isinstance(emitter,
    TransportContract)`` for both the thin adaptor and the fat peer — the
    machine proof that ONE contract spans the spectrum. The method waist here is
    exactly the load-bearing subset of ``composeio.transport.Transport`` that
    both poles implement; a concrete emitter is free to carry the full
    ``Transport`` ABC (subscribe/unsubscribe/subscribe_pattern) on top.
    """

    profile: TransportProfile

    def send(self, message: Any) -> Any: ...

    def subscribe_all(self, callback: Callable[[Any], None]) -> Any: ...

    def start(self) -> Any: ...

    def stop(self) -> Any: ...

    @property
    def is_connected(self) -> bool: ...


__all__ = [
    "QoS",
    "Directionality",
    "FarSide",
    "TransportProfile",
    "TransportContract",
    "LinkDeclaration",
    "LINK_KINDS",
    "LINK_IN_PROCESS",
    "TIME_RELATIONS",
    "time_relation_of",
    "apply_link_time_relation",
    "link_declaration",
    "GATEWAY_NODE_ID_MIN",
    "GATEWAY_NODE_ID_MAX",
    "require_gateway_node_id",
    "prefixes_allowed",
    "check_state_size",
]
