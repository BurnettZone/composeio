#!/usr/bin/env python3
"""CAN transport binding — ComposeBus over a CAN device bus.

DP-CIO-6: the same bus semantics over CAN as over MQTT/UART/local. An app calls
`publish_state(ns, value)` and never learns which substrate carried it.

FAR-SIDE TYPE: `MAPPED_DEVICE_BUS` per [BPR-TRANSPORT-CONTRACT]. CAN has no
native retained messages, no last-will, no broker-side subscription filtering and
no QoS — so those semantics are MAPPED or HONESTLY DEGRADED here rather than
faked. A degraded semantic that pretends to work is worse than one that reports
itself, which is the whole lesson of this phase.

NO HARDWARE REQUIRED (David, 2026-08-08: "I don't have CAN hardware wired up
currently... but DO make it a real Transport"). The default backend is an
in-process LOOPBACK that implements the full frame path — encode, arbitration-id
assignment, filter match, decode — so every semantic is testable today and the
real interface is a one-word config change when the hardware is wired:

    transports:
      - {type: can, channel: loopback}          # today: no hardware
      - {type: can, channel: can0, backend: socketcan}   # when wired

WIRE MAPPING — the part that makes CAN a good fit
-------------------------------------------------
A CAN frame is an 11/29-bit ARBITRATION ID plus <=8 data bytes. The id is not an
address — receivers filter on it in hardware, which means a namespace hash IN the
id gives us subscription filtering for free, at the controller, with zero CPU on
uninterested nodes. That is why CAN suits a pub/sub bus and i2c does not.

    29-bit extended id:  [ 3b prio ][ 4b type ][ 16b ns_id ][ 4b src ][ 2b scope ]
    payload:             the value, encoded per state engine (reuses
                         `transport_uart`'s encoder — the SAME value encoding as
                         the UART substrate, so an MCU speaks one dialect)

[BP-CAN-ID] v2, ratified 2026-08-13, and it ENDS [BP-CAN-ID-DIVERGENCE]. There
were two layouts in this repo that disagreed about what arbitration is FOR:
`ns_hash(16)|type(4)|src(9)` in the firmware and the deployed bridge, and
`type(4)|scope(2)|ns(16)|seq(7)` here. There is now exactly one, spoken by
`cyd/src/bus_can_id.h`, `services/can_mqtt_bridge` and this module, and
parity-tested (env:native_can_id).

Field by field, because each one is load-bearing:

  prio(3)   [BP-WIRE-PRIORITY] — `composeio.transport.priority_for`, a RULE with
            a default rather than a list. SENDER-SIDE ONLY: nothing decodes it.
            Before it existed, `ns_hash` sat in the top 16 bits, so arbitration
            priority was a pseudo-random function of the namespace NAME —
            `throttle/left` (0x03F6) won everything by luck and `shields`
            (0xCC50) was the lowest-priority thing on the bus.
  type(4)   [BP-TYPE-CODES], UNCHANGED and deliberately NOT renumbered by
            urgency. Renumbering was proposed and rejected: it breaks UART for a
            property UART cannot use (point-to-point has no arbitration), welds
            identity to urgency permanently, and cannot solve WITHIN-class
            priority by construction. `prio` makes it unnecessary.
  ns_id(16) `composeio.config.namespace_hash`, CRC-16/CCITT-FALSE. Same width as
            before, so no new collision exposure — the existing 16-bit birthday
            curve (2.3% at 56 namespaces, 39% at 256) is inherited, not worsened.
  src(4)    An ALLOCATED node id, 1..15, with 0 meaning UNASSIGNED. Not a hash
            slice: the old `hash(source) & 0x1FF` was a nine-bit smear of a
            salted string hash that changed between two runs of the same
            process. Four bits is a diagnostic, not an address.
  scope(2)  local/global/remote/auto, AT THE BOTTOM. This field did not exist in
            the layout the bridge and the firmware spoke, so `scope` was silently
            LOST on every CAN round trip and reconstructed as "global" on the far
            side. That is load-bearing for the mothercard/daughtercard
            architecture: an internal CAN trunk is a LOCALITY, and a relay that
            cannot see scope leaks all local chatter upstream.

WHY `scope` IS AT THE BOTTOM AND NOT UNDER `type`. Directly under `type` it
becomes a second, undesigned arbitration axis — and a backwards one, since
`auto` (3) is the default for anything unspecified and would land every
unspecified message at the bottom of its class. Below `ns_id` it cannot distort
arbitration between different messages at all.

`seq(7)` is GONE. Its own docstring described it as "a rolling counter with no
consumer that needs 512 values"; nothing ever read it.

BRIDGING STAYS FIRST-CLASS. `services/can_mqtt_bridge` translates between two
LIVE substrates (MQTT and CAN both running); this Transport lets an app speak CAN
ALONE. They are complementary, not alternatives, and registering this does not
retire that bridge.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from composeio.transport import (
    BusMessage, MessageType, Transport,
    PRIORITY_BITS, WIRE_TYPE_CODE_BITS,
    message_type_for_wire_code, priority_for, wire_code_for_type,
)
from composeio.transport_uart import TextRefusals, TextTooLong
from composebus.transport import (
    ActuationAllowMixin, claim_namespace_hash, is_relayed, namespace_hash,
)
from composebus.transport_contract import (
    GATEWAY_NODE_ID_MAX, GATEWAY_NODE_ID_MIN, FarSide, LinkDeclaration,
    TransportProfile, apply_link_time_relation, check_state_size,
    require_gateway_node_id,
)

logger = logging.getLogger(__name__)

# --- [BP-CAN-ID] v2 --------------------------------------------------------- #
# 29-bit extended id: [3b prio][4b type][16b ns_id][4b src][2b scope]
# Widths first, then shifts DERIVED from them, so the layout is stated once and
# a change cannot leave a shift behind. 3+4+16+4+2 == 29 is asserted below.
_PRIO_BITS = PRIORITY_BITS                          # 3 — [BP-WIRE-PRIORITY]
_TYPE_BITS = WIRE_TYPE_CODE_BITS                    # 4 — [BP-TYPE-CODES]
_NS_HASH_BITS = 16
_SRC_BITS = 4
_SCOPE_BITS = 2

CAN_ID_BITS = 29
assert _PRIO_BITS + _TYPE_BITS + _NS_HASH_BITS + _SRC_BITS + _SCOPE_BITS \
    == CAN_ID_BITS, "[BP-CAN-ID] v2 must sum to exactly 29 bits"

_SCOPE_SHIFT = 0                                                  # 0
_SRC_SHIFT = _SCOPE_BITS                                          # 2
_NS_HASH_SHIFT = _SRC_SHIFT + _SRC_BITS                           # 6
_TYPE_SHIFT = _NS_HASH_SHIFT + _NS_HASH_BITS                      # 22
_PRIO_SHIFT = _TYPE_SHIFT + _TYPE_BITS                            # 26

_PRIO_MASK = (1 << _PRIO_BITS) - 1
_TYPE_MASK = (1 << _TYPE_BITS) - 1
_NS_HASH_MASK = (1 << _NS_HASH_BITS) - 1
_SRC_MASK = (1 << _SRC_BITS) - 1
_SCOPE_MASK = (1 << _SCOPE_BITS) - 1
CAN_ID_MASK = (1 << CAN_ID_BITS) - 1

#: `src` == 0 means "this node has no allocated id". Honest, and distinguishable
#: from node 1 — which a hash slice never was.
NODE_ID_UNASSIGNED = 0
NODE_ID_MAX = _SRC_MASK                                           # 15

# Type codes are NOT declared here — `wire_code_for_type` /
# `message_type_for_wire_code` ARE the table ([BP-TYPE-CODES], one
# implementation reused by reference). Scope codes are the spec's 2-bit enum
# from [BP-MSG-FIELDS]; `auto` is carried as `auto` (3) and resolved by the
# receiving runtime, not collapsed to `global` on the wire as it was before.
_SCOPE_CODES = {"local": 0x0, "global": 0x1, "remote": 0x2, "auto": 0x3}
_CODE_SCOPES = {v: k for k, v in _SCOPE_CODES.items()}


def _ns_hash(namespace: str) -> int:
    """The SHARED namespace hash — same function UART and the CAN bridge use:
    `composebus.transport.namespace_hash` (composebus 0.1.6), a pure function."""
    return int(namespace_hash(namespace)) & _NS_HASH_MASK


def node_id_from_env(default: int = NODE_ID_UNASSIGNED) -> int:
    """`COMPOSEIO_CAN_NODE_ID` -> an allocated node id, or 0 (unassigned).

    OUT OF RANGE IS NOT MASKED. `& 0xF` would turn node 16 into node 0 and node
    17 into node 1 — two nodes claiming one id, diagnosable only from a capture.
    A bad value is refused loudly and the node stays unassigned, which is a
    condition anything reading a capture can see.
    """
    raw = os.environ.get("COMPOSEIO_CAN_NODE_ID")
    if raw is None or raw == "":
        return default
    try:
        node = int(raw, 0)
    except ValueError:
        logger.error("COMPOSEIO_CAN_NODE_ID=%r is not an integer — this node "
                     "stays UNASSIGNED (src=0), not silently renumbered.", raw)
        return NODE_ID_UNASSIGNED
    if not (NODE_ID_UNASSIGNED <= node <= NODE_ID_MAX):
        logger.error("COMPOSEIO_CAN_NODE_ID=%d is outside 0..%d ([BP-CAN-ID] "
                     "src is 4 bits) — this node stays UNASSIGNED (src=0). It "
                     "is NOT masked: 16 would become 0 and collide.",
                     node, NODE_ID_MAX)
        return NODE_ID_UNASSIGNED
    return node


def encode_arbitration_id(namespace: str, mtype: MessageType, scope: str,
                          node_id: int = NODE_ID_UNASSIGNED,
                          priority: Optional[int] = None) -> int:
    """(namespace, type, scope, node) -> a 29-bit CAN arbitration id.

    `priority` defaults to the ratified rule (`transport.priority_for`); pass it
    explicitly only to override a tier deliberately, never to invent one.

    Raises `UnmappedMessageType` for a type with no allocated wire code —
    every allocated type fits the 4-bit field, so refusing is honest where
    substituting STATE was not ([BP-TYPE-CODES]).
    """
    prio = priority_for(namespace, mtype) if priority is None else priority
    return ((prio & _PRIO_MASK) << _PRIO_SHIFT) \
        | ((wire_code_for_type(mtype) & _TYPE_MASK) << _TYPE_SHIFT) \
        | ((_ns_hash(namespace) & _NS_HASH_MASK) << _NS_HASH_SHIFT) \
        | ((int(node_id) & _SRC_MASK) << _SRC_SHIFT) \
        | ((_SCOPE_CODES.get(scope, 0x3) & _SCOPE_MASK) << _SCOPE_SHIFT)


def decode_arbitration_id(
        arb_id: int) -> Tuple[int, Optional[MessageType], str, int]:
    """Inverse of `encode_arbitration_id` -> (ns_hash, type, scope, src).

    `type` is None when the id carries an unallocated code (10..15) — the
    caller drops the frame and says so. It is never guessed as STATE.

    `prio` is NOT returned. It is the sender's own opinion of its own urgency,
    it has already done its only job (winning or losing arbitration) by the time
    a receiver sees the frame, and a receiver that acted on it would be routing
    on an unverifiable claim. Read it from a capture, not from a decoder.
    """
    return (
        (arb_id >> _NS_HASH_SHIFT) & _NS_HASH_MASK,
        message_type_for_wire_code((arb_id >> _TYPE_SHIFT) & _TYPE_MASK),
        _CODE_SCOPES.get((arb_id >> _SCOPE_SHIFT) & _SCOPE_MASK, "auto"),
        (arb_id >> _SRC_SHIFT) & _SRC_MASK,
    )


def arbitration_priority(arb_id: int) -> int:
    """The 3-bit tier an id was SENT with. For captures and tests only."""
    return (arb_id >> _PRIO_SHIFT) & _PRIO_MASK


def can_id_ns_hash(arb_id: int) -> int:
    """The namespace hash out of an id — for naming a frame that DIDN'T decode.

    Exists so a caller that has to report an undecodable frame does not open-code
    the shift. Every open-coded `(id >> 13) & 0xFFFF` in this repo was a copy of
    the layout, and copies of the layout are what [BP-CAN-ID-DIVERGENCE] was.
    """
    return (arb_id >> _NS_HASH_SHIFT) & _NS_HASH_MASK


class LoopbackCANBus:
    """In-process stand-in for a CAN interface — the hardware-free backend.

    Implements the only two operations a CAN controller owes us: send a frame,
    and deliver frames to a receiver. Frames are delivered to every OTHER
    attached node, never back to the sender, which is what a real bus does (a
    node does not receive its own transmission).
    """

    def __init__(self) -> None:
        self._nodes: List[Callable[[int, bytes], None]] = []
        self._lock = threading.RLock()
        self.sent: List[Tuple[int, bytes]] = []      # inspectable in tests

    def attach(self, on_frame: Callable[[int, bytes], None]) -> None:
        with self._lock:
            self._nodes.append(on_frame)

    def detach(self, on_frame: Callable[[int, bytes], None]) -> None:
        with self._lock:
            if on_frame in self._nodes:
                self._nodes.remove(on_frame)

    def send(self, arb_id: int, data: bytes, sender=None) -> None:
        with self._lock:
            self.sent.append((arb_id, data))
            targets = [n for n in self._nodes if n is not sender]
        for n in targets:
            try:
                n(arb_id, data)
            except Exception as exc:               # one bad node never stops the bus
                logger.warning("CAN loopback node raised: %r", exc)


# One shared loopback per channel name, so two CANTransports on "loopback"
# actually see each other — that is what makes an end-to-end test meaningful.
_LOOPBACKS: Dict[str, LoopbackCANBus] = {}
_LOOPBACK_LOCK = threading.RLock()


def loopback_bus(channel: str = "loopback") -> LoopbackCANBus:
    with _LOOPBACK_LOCK:
        return _LOOPBACKS.setdefault(channel, LoopbackCANBus())


def _reset_loopbacks_for_tests() -> None:
    with _LOOPBACK_LOCK:
        _LOOPBACKS.clear()


#: REQ-CAN-EVENT-COUNTER's constants: a 4-bit counter, checked with a window of 8.
CAN_COUNTER_MODULUS = 16
CAN_COUNTER_WINDOW = 8


class CanCounterCheck:
    """The receiver's check of the 4-bit per-name counter on CAN
    ([REQ-CAN-EVENT-COUNTER]).

    `observe(name, counter) -> (verdict, missing)` with SeqChecker's
    vocabulary. For a step d = (new - last) mod 16: 1 is "ok", 0 "duplicate",
    2 to 8 a "gap" of d - 1, and a larger d a backward jump of 16 - d:
    "reordered" up to half the window (4), "restart" beyond it. `missing` is 0
    for every verdict but "gap". Window 8 and modulus 16 are the
    requirement's constants, so the constructor takes no arguments. One
    instance per receiver; names never affect each other.

    THE WIRE COUNTER IS DEFERRED ([REQ-CAN-EVENT-COUNTER]): 0.1.6 ships this check
    and puts NO counter on the wire. The CAN frame is shared with the C++
    firmware (BP-CAN wire format v2), a counter nibble would break it, and a
    command travels as a STATE frame, so a receiver could not tell which
    frames carry one. REQ-CAN-EVENT-COUNTER's wire half waits for a CAN wire
    format v3; until then a CAN receive-buffer overrun is not detected per
    name (the link layer's ACK and retransmit remain).
    """

    def __init__(self) -> None:
        self._last: Dict[str, int] = {}
        self._lock = threading.Lock()

    def observe(self, name: str, counter: int) -> Tuple[str, int]:
        counter = int(counter) % CAN_COUNTER_MODULUS
        with self._lock:
            last = self._last.get(name)
            if last is None:
                self._last[name] = counter
                return ("first", 0)
            d = (counter - last) % CAN_COUNTER_MODULUS
            if d == 0:
                return ("duplicate", 0)
            if d <= CAN_COUNTER_WINDOW:
                self._last[name] = counter
                return ("ok", 0) if d == 1 else ("gap", d - 1)
            back = CAN_COUNTER_MODULUS - d
            if back <= CAN_COUNTER_WINDOW // 2:
                return ("reordered", 0)
            self._last[name] = counter
            return ("restart", 0)


#: The worst-case bits of a classic 8-byte extended frame with stuffing, and
#: the design load: max_send_msgs_per_s = bitrate / 160 x 0.4
#: ([REQ-CAN-TRANSPORT-DECLARATION]); 1,250 at 500 kbit/s.
CAN_FRAME_BITS_WORST_CASE = 160
CAN_DESIGN_LOAD = 0.4

#: `CANTransport.bitrate` when none is given, as in 0.1.5. No backend reads
#: it: the native SocketCAN backend takes its bitrate from the interface
#: config ([REQ-CAN-TRANSPORT-DECLARATION]). The declared send rate is computed only
#: from a bitrate passed explicitly ([REQ-TRANSPORT-DECLARED-RATES]).
DEFAULT_BACKEND_BITRATE = 500000
_BITRATE_UNSET = object()


def can_link_declaration(bitrate: Optional[int] = None) -> LinkDeclaration:
    """LINK-CAN-CLASSIC as this transport declares it: 8-byte frames, no
    retain, identity through the gateway node id, neither source nor seq nor
    present_at nor gw carried, and a send rate from `bitrate` when one is
    known (None otherwise: a segment configured outside the process has a rate
    the transport does not know)."""
    rate = (None if bitrate is None
            else bitrate / CAN_FRAME_BITS_WORST_CASE * CAN_DESIGN_LOAD)
    return LinkDeclaration(
        max_payload_bytes=8,
        max_send_msgs_per_s=rate,
        retains_state=False,
        carries_identity=True,
        carries_source=False,
        carries_seq=False,
        carries_present_at=False,
        carries_gw=False,
        carried_kinds=frozenset({"state", "event", "command", "ack"}),
    )


class CANTransport(ActuationAllowMixin, Transport):
    """ComposeBus over CAN. Backend defaults to in-process loopback.

    composebus 0.1.6 gateway identity ([SPEC:BUS-GATEWAY-IDENTITY]): kind
    `can`; a `gateway` node (ids 12 to 15) is the only one that sends a
    relayed message; each received frame's arrived_via detail is its src, and
    a frame from a gateway id sets `via_gateway`; the namespace hash is claimed
    through `claim_namespace_hash`, so a collision is refused and counted,
    never overwritten; a message larger than the 8-byte frame is refused and
    counted; each frame's priority tier is its bus's. No per-name counter is
    put on the wire ([REQ-CAN-EVENT-COUNTER], see CanCounterCheck).
    """

    kind = "can"

    #: How long a gateway listens at start() for a frame carrying its own src
    #: ([REQ-CAN-GATEWAY-OWN-ID-HEARD]).
    GATEWAY_START_LISTEN_S = 0.25

    def __init__(self, channel: str = "loopback", bitrate=_BITRATE_UNSET,
                 backend: Optional[str] = None, app_id: str = "composeio",
                 node_id: Optional[int] = None, **kwargs) -> None:
        """Keyword-only, besides the parameters above: `gateway` (False by
        default), taken here; and the base keywords `transport_id` and
        `actuation_allow`, which go on to the bases that declare them
        (ActuationAllowMixin, Transport). Any other keyword raises TypeError
        there."""
        gateway = kwargs.pop("gateway", False)
        super().__init__(**kwargs)
        self.channel = channel
        explicit_bitrate = bitrate is not _BITRATE_UNSET and bitrate is not None
        self.bitrate = bitrate if explicit_bitrate else DEFAULT_BACKEND_BITRATE
        self.app_id = app_id
        #: True for a gateway node: sends relayed messages, at node id 12 to 15
        #: on a real backend ([REQ-CAN-GATEWAY-ID-RANGE]).
        self.gateway = bool(gateway)
        self.profile = TransportProfile.bridge(
            FarSide.MAPPED_DEVICE_BUS,
            link=can_link_declaration(self.bitrate if explicit_bitrate else None))
        # Counters (read-only by convention; integers that only rise).
        self.hash_collisions = 0
        self.oversize_refused = 0
        #: Texts over the 200 a framed value holds: they have no wire form at all (also counted in oversize_refused).
        self.refused_texts = TextRefusals()
        self.own_src_seen = 0
        self.relayed_send_refused = 0
        #: Always 0: a CAN frame carries no gw, ttl_ms or present_at, so it
        #: cannot hold a malformed one (as for UART, [REQ-TRANSPORT-MALFORMED-ENVELOPE]).
        self.malformed = 0
        self.present_at_degraded = 0
        #: The bus whose on_attach this transport last received: its priority
        #: table places each frame ([REQ-CAN-FRAME-PRIORITY-TIER]).
        self._bus = None
        self._listening = False
        self._own_src_heard = threading.Event()
        # The ALLOCATED 4-bit node id in the `src` field ([BP-CAN-ID] v2).
        # Defaults to 0 = UNASSIGNED, which is the truth for a node nobody has
        # allocated one to — it is not a fallback identity, and two unassigned
        # nodes are visibly indistinguishable rather than accidentally distinct.
        self.node_id = node_id_from_env() if node_id is None else int(node_id)
        if not (NODE_ID_UNASSIGNED <= self.node_id <= NODE_ID_MAX):
            raise ValueError(
                f"node_id {self.node_id} is outside 0..{NODE_ID_MAX} — the "
                f"[BP-CAN-ID] src field is 4 bits and is NOT masked here, "
                f"because masking makes 16 and 0 the same node.")
        # `socketcan` only when explicitly asked for OR when a non-loopback
        # channel is named. Default stays hardware-free so nothing in CI or on a
        # dev laptop needs a CAN interface to exercise the semantics.
        self.backend = backend or ("loopback" if channel == "loopback" else "socketcan")
        self._subs: Dict[str, List[Callable[[BusMessage], None]]] = {}
        self._all: List[Callable[[BusMessage], None]] = []
        # ns-hash -> namespace, so an inbound frame can be resolved back to a
        # name. CAN carries only the HASH, so a namespace we have never sent or
        # subscribed is genuinely unresolvable — reported, never guessed.
        self._hash_to_ns: Dict[int, str] = {}
        # THE WELL-KNOWN ANNOUNCEMENT ROOT, pre-registered before anything else
        # ([PLAN G1]). Without it this transport can name only namespaces IT has
        # sent or subscribed — so `composeio fleet --transport type=can` could
        # observe frames from a board and never learn what they were called,
        # because `_device/<id>/*` embeds a device id the tool is trying to
        # discover. One constant entry, and the rest is announced.
        from composeio.ns_announce import (
            NS_ANNOUNCE, NS_ANNOUNCE_HASH, AnnounceLearner)
        self._hash_to_ns[NS_ANNOUNCE_HASH] = NS_ANNOUNCE
        #: Namespaces this transport learned from a CAN-side announcement, so a
        #: caller can tell a discovered name from one it configured itself.
        self.announced: Dict[str, int] = {}
        self._announce_learner = AnnounceLearner(
            self._learn_announced, label=f"can:{channel}")
        self._lock = threading.RLock()
        self._started = False
        self._loop: Optional[LoopbackCANBus] = None
        self._can = None
        # Bind the rx callback ONCE. `self._on_frame` yields a NEW bound-method
        # object on every attribute access, so `node is not sender` identity
        # checks silently never match — which made the loopback deliver a frame
        # back to its own sender (a real CAN node never hears its own
        # transmission). Caught by the round-trip test; keep the single binding.
        self._frame_cb = self._on_frame

    # -- composebus 0.1.6 declarations ------------------------------------- #
    @property
    def is_can_backend(self) -> bool:
        """True: this transport is a CAN backend (read-only)."""
        return True

    @property
    def controller_state(self) -> Optional[str]:
        """`error-active`, `error-passive` or `bus-off`, or None: unknown. No
        backend here reads the controller, so it is None, never a guess."""
        return None

    @property
    def tec(self) -> Optional[int]:
        """The controller's transmit error counter, or None: unknown."""
        return None

    @property
    def rec(self) -> Optional[int]:
        """The controller's receive error counter, or None: unknown."""
        return None

    @property
    def restart_count(self) -> Optional[int]:
        """The controller's restarts since start, or None: unknown."""
        return None

    def on_attach(self, bus) -> None:
        """Remember the bus (its priority table places each frame) and warn
        for a wildcard of the actuation table that covers a protected name."""
        self._bus = bus
        super().on_attach(bus)

    def _priority(self, message: BusMessage) -> int:
        bus = self._bus
        if bus is not None and hasattr(bus, "priority_for"):
            return bus.priority_for(message.namespace, message.type)
        return priority_for(message.namespace, message.type)

    def encoded_size(self, message: BusMessage) -> int:
        """The length of the CAN frame data for this message. A text too long to have a wire form is not encoded: the size
        it would take is returned (always over 8), so a size check refuses it like any other oversize state."""
        try:
            return len(self._encode_value(message.value))
        except TextTooLong as exc:
            return 1 + exc.size

    # -- lifecycle ---------------------------------------------------------- #
    def start(self) -> None:
        if self._started:
            return
        # A gateway on a real backend must sit in the gateway range
        # ([REQ-CAN-GATEWAY-ID-RANGE]); the loopback backend is exempt.
        require_gateway_node_id(self.node_id, self.backend, self.gateway)
        if self.gateway:
            # The start listen is ARMED before the first frame can arrive: on a
            # real backend the rx thread may read one before the listen begins,
            # and a frame with our own src read then would only be counted
            # (found by the mocked-reader test).
            self._own_src_heard.clear()
            self._listening = True
        try:
            self._open_backend()
        except BaseException:
            self._listening = False
            raise
        if self.gateway:
            self._listen_for_own_id()
        logger.info("CAN transport up on %s (backend=%s)", self.channel, self.backend)

    def _open_backend(self) -> None:
        if self.backend == "loopback":
            self._loop = loopback_bus(self.channel)
            self._loop.attach(self._frame_cb)
            self._started = True
        else:
            # Real hardware, NATIVE per [DD-CAN-NATIVE-PER-TIER]: the stdlib
            # SocketCAN reader, imported lazily and ONLY on this branch, so the
            # loopback path has no socketcan dependency at all. No bitrate is
            # passed: SocketCAN takes it from the interface config (`ip link
            # set can0 type can bitrate ...`), never from userspace, and the
            # declared send rate comes only from an explicit config bitrate
            # ([REQ-TRANSPORT-DECLARED-RATES], [REQ-CAN-TRANSPORT-DECLARATION]).
            from composeio.peer.socketcan import open_can
            self._can = open_can(self.channel)
            reader = self._can
            self._started = True
            # The thread is handed the reader it was started with and ends
            # when that reader is no longer this transport's, so a quick
            # stop() and start() never leaves two rx threads reading
            # (covered by the quick-restart test).
            threading.Thread(target=self._rx_loop, args=(reader,),
                             name=f"can-rx:{self.channel}", daemon=True).start()

    def _listen_for_own_id(self) -> None:
        """A gateway listens GATEWAY_START_LISTEN_S at start and refuses to
        start, naming its node id, when a frame with its own src arrives: a
        node never hears its own frames, and two gateways sending identical
        frames raise no error frame ([REQ-CAN-GATEWAY-OWN-ID-HEARD]). start()
        arms the listen before the backend opens."""
        try:
            heard = self._own_src_heard.wait(self.GATEWAY_START_LISTEN_S)
        finally:
            self._listening = False
        if heard:
            self.stop()
            raise ValueError(
                f"CAN gateway on {self.channel!r} heard a frame with its own "
                f"node id {self.node_id} during its start listen: another node "
                f"uses node id {self.node_id}; refusing to start")

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.detach(self._frame_cb)
        self._started = False
        can, self._can = self._can, None
        if can is not None:
            try:
                can.close()
            except Exception:
                pass

    @property
    def is_connected(self) -> bool:
        """Operational.

        A PROPERTY — as the ABC declares and as every other transport
        implements. All 12 call sites read it as an attribute
        (`self._global.is_connected`, no parens), so a plain method hands them a
        bound object that is always truthy and a dead CAN link would report
        CONNECTED forever.

        I wrote this as a plain method first and a conformance test caught it.
        CORRECTION to my own earlier note here, which claimed the ABC declared it
        with `def` and that implementations diverged: that was wrong — I misread
        the `def` line without its `@property` decorator. The ABC was correct all
        along and this class was the sole outlier. The real gap was that ABCs do
        not ENFORCE property-ness, now closed by `Transport.__init_subclass__`.

        Loopback is simply "started": an in-process bus cannot be unreachable.
        Real hardware also requires a live interface handle, so a cable pulled at
        runtime reports honestly rather than looking up.
        """
        if not self._started:
            return False
        return True if self.backend == "loopback" else self._can is not None

    # -- Transport ABC ------------------------------------------------------ #
    def send(self, message: BusMessage) -> None:
        # A relayed message goes on CAN only from a gateway node id, so a
        # receiver reads every relayed frame as relayed by its source id
        # ([REQ-CAN-RELAYED-SEND-FROM-GATEWAY-ID]).
        if not self.gateway and is_relayed(message):
            self.relayed_send_refused += 1
            logger.warning(
                "CAN: %s is relayed and node %d is not a gateway: no frame "
                "sent (relayed_send_refused=%d)", message.namespace,
                self.node_id, self.relayed_send_refused)
            return
        # present_at does not cross CAN: the frame carries the value only, so
        # the message acts at once on the CAN side ([REQ-PRESENT-AT-CAN]).
        # The SIZE CHECK COMES FIRST ([REQ-CAN-OVERSIZE-STATE]): a message refused
        # for its size sends nothing, so it must not claim its name's hash
        # either, or a later colliding name that could be sent is refused.
        try:
            data = self._encode_value(message.value)
        except TextTooLong as exc:
            # Too long to have a wire form at all (over WIRE_TEXT_ROOM): refused like any other oversize state, and
            # said the first time and then one line in 10 s, so a repeated state does not fill the log.
            self.oversize_refused += 1
            if self.refused_texts.note():
                logger.warning(
                    "CAN: %s: %s - DROPPED, not truncated: refused (oversize_refused=%d; one line every %d s at most).",
                    message.namespace, exc, self.oversize_refused, int(TextRefusals.LOG_INTERVAL_S))
            return
        if not check_state_size(len(data), self.profile.link):
            # HONEST DEGRADATION, not silent truncation: a classic CAN frame is
            # 8 bytes and no fragmenter ships ([REQ-CAN-OVERSIZE-STATE]).
            self.oversize_refused += 1
            logger.warning(
                "CAN: %s payload is %d bytes (>8); classic CAN cannot carry it "
                "— DROPPED, not truncated or fragmented: refused "
                "(oversize_refused=%d).",
                message.namespace, len(data), self.oversize_refused)
            return
        # The hash is CLAIMED, never assigned: a name whose hash another name
        # holds is refused, counted and logged, and the incumbent keeps it
        # ([REQ-CAN-HASH-COLLISION-SEND]).
        with self._lock:
            verdict = claim_namespace_hash(self._hash_to_ns, message.namespace)
            incumbent = self._hash_to_ns.get(_ns_hash(message.namespace))
        if verdict == "collision":
            self.hash_collisions += 1
            logger.error(
                "CAN: %r hashes to 0x%04X, already held by %r: frame NOT sent "
                "(hash_collisions=%d)", message.namespace,
                _ns_hash(message.namespace), incumbent, self.hash_collisions)
            return
        if not self._started:
            self.start()
        # `message.scope or "auto"` — NOT "global". An unset scope means the
        # sender did not say, and `auto` is exactly the bus's word for that;
        # substituting "global" was a claim about locality nobody made, and on a
        # mothercard trunk that claim is what leaks local chatter upstream.
        # The tier is the attached bus's ([REQ-CAN-FRAME-PRIORITY-TIER]).
        arb = encode_arbitration_id(message.namespace, message.type,
                                    message.scope or "auto", self.node_id,
                                    priority=self._priority(message))
        if self._loop is not None:
            self._loop.send(arb, data, sender=self._frame_cb)
        elif self._can is not None:
            # [BP-CAN-ID] v2 is a 29-bit id: an extended frame.
            self._can.send(arb, data, eff=True)

    def subscribe(self, namespace: str, callback: Callable[[BusMessage], None]) -> None:
        # Claimed like a send: a colliding name is not recorded, and the
        # incumbent keeps the hash however it got it
        # ([REQ-CAN-HASH-COLLISION-SUBSCRIBE]).
        with self._lock:
            verdict = claim_namespace_hash(self._hash_to_ns, namespace)
            incumbent = self._hash_to_ns.get(_ns_hash(namespace))
            if verdict != "collision":
                self._subs.setdefault(namespace, []).append(callback)
        if verdict == "collision":
            self.hash_collisions += 1
            logger.error(
                "CAN: subscription to %r refused: its hash 0x%04X is held by %r "
                "(hash_collisions=%d)", namespace, _ns_hash(namespace),
                incumbent, self.hash_collisions)

    def subscribe_all(self, callback: Callable[[BusMessage], None]) -> None:
        with self._lock:
            self._all.append(callback)

    def unsubscribe(self, namespace: str, callback: Callable[[BusMessage], None]) -> None:
        with self._lock:
            if callback in self._subs.get(namespace, []):
                self._subs[namespace].remove(callback)

    # -- rx ------------------------------------------------------------------ #
    def _rx_loop(self, reader) -> None:
        """Read `reader`, the native reader this thread was started with, one
        guarded tick per frame ([CXC-SOB-TICK-SURVIVES]): an exception in one
        read is logged and the loop goes on. The loop ends when `reader` is no
        longer this transport's reader: on stop(), and on a stop() and start()
        that opened a new one, whose own thread reads it."""
        from composeio.source_bus import guarded_tick
        tick = guarded_tick(lambda: self._rx_once(reader),
                            name=f"can-rx:{self.channel}")
        while self._started and self._can is reader:
            tick()

    def _rx_once(self, reader=None) -> None:
        """One read of the native reader: `read_frame` gives a valid data frame
        `(arb, eff, data)` or None (RTR, error and over-DLC frames are dropped
        inside the reader). ComposeBus over CAN rides 29-bit extended ids only,
        so a standard frame is not ours and is ignored, as
        services/can_mqtt_bridge does ([REQ-CAN-TRANSPORT-DECLARATION])."""
        can = self._can if reader is None else reader
        if can is None or can is not self._can:
            return                       # stopped, or a newer reader took over
        try:
            frame = can.read_frame(timeout=1.0)
        except Exception:
            if not self._started or can is not self._can:
                return                   # the reader was closed by stop()
            time.sleep(0.5)              # a reader failing at once must not spin
            raise
        if frame is None:
            return
        arb, eff, data = frame
        if eff:
            self._on_frame(arb, bytes(data))

    def _learn_announced(self, name: str) -> str:
        """Install a name a NODE told us about. Refuses a collision, loudly.

        The incumbent keeps the hash for the same reason the bridge's rule says
        so: whatever is already mapped may be in use, and a name we have never
        carried cannot be. An announcement is evidence, not authority."""
        h = _ns_hash(name)
        with self._lock:
            verdict = claim_namespace_hash(self._hash_to_ns, name)
            incumbent = self._hash_to_ns.get(h)
            if verdict == "collision":
                self.hash_collisions += 1
                logger.error(
                    "CAN: announced namespace %r hashes to 0x%04X, already held "
                    "by %r — REFUSING the newcomer. Frames carrying 0x%04X keep "
                    "resolving to %r. A 16-bit id collides with ~2.3%% "
                    "probability at 56 namespaces; announcement makes that "
                    "VISIBLE, it does not make it rarer.", name, h, incumbent,
                    h, incumbent)
                return "collision"
            self.announced[name] = h
        return verdict

    def _on_frame(self, arb_id: int, data: bytes) -> None:
        ns_hash, mtype, scope, src = decode_arbitration_id(arb_id)
        # A frame carrying OUR OWN src is another node using our id: a node
        # never hears its own transmission ([REQ-CAN-GATEWAY-OWN-ID-HEARD]).
        if src == self.node_id and src != NODE_ID_UNASSIGNED:
            if self._listening:
                self._own_src_heard.set()
                return
            self.own_src_seen += 1
        # THE WELL-KNOWN ROOT IS CONSUMED, NOT DELIVERED ([PLAN G3]). It carries
        # config_chunk frame values, not a bus value: handing `[seq][content]`
        # to a subscriber as though it were a reading would deliver binary
        # fragments under a name that looks like a device state.
        from composeio.ns_announce import NS_ANNOUNCE_HASH
        if ns_hash == NS_ANNOUNCE_HASH:
            self._announce_learner.on_frame(src, bytes(data))
            return
        if mtype is None:
            logger.warning(
                "CAN: frame id 0x%08x carries unallocated message-type code %d "
                "(allocated 0..9, see [BP-TYPE-CODES]) — DROPPED, not guessed.",
                arb_id, (arb_id >> _TYPE_SHIFT) & _TYPE_MASK)
            return
        with self._lock:
            ns = self._hash_to_ns.get(ns_hash)
        if ns is None:
            # A hash we have never seen. CAN carries no namespace STRING, so this
            # is unresolvable by construction — report it rather than invent a
            # name or drop it in silence.
            logger.warning(
                "CAN: frame for unknown namespace hash 0x%04x — no "
                "subscription, prior send, or announcement maps it; ignored. A "
                "node that announces its names on the well-known root makes "
                "this resolvable with no configuration ([PLAN G]); one that "
                "cannot announce stays an irreversible number.", ns_hash)
            return
        # `scope` comes OFF THE WIRE now. It used to be reconstructed as
        # "global" because the layout had no scope field, so every CAN round
        # trip silently relabelled a local message as a global one.
        # `src` names the transmitting node when one has been allocated; it is
        # diagnostic only and never becomes the message's identity.
        source = f"can:{self.channel}"
        if src != NODE_ID_UNASSIGNED:
            source = f"{source}:node{src}"
        msg = BusMessage(namespace=ns, type=mtype, value=self._decode_value(data),
                         source=source, scope=scope)
        # The frame's src is arrived_via's detail (the bus stamps
        # `<transport_id>:<src>`), and a frame from a gateway node id is
        # relayed ([REQ-ARRIVED-VIA-ANNOTATION]).
        msg.arrived_via = f"{self.transport_id}:{src}"
        msg.via_gateway = GATEWAY_NODE_ID_MIN <= src <= GATEWAY_NODE_ID_MAX
        msg, degraded = apply_link_time_relation(msg, self.profile.link)
        if degraded:
            self.present_at_degraded += 1
        with self._lock:
            targets = list(self._subs.get(ns, [])) + list(self._all)
        for cb in targets:
            try:
                cb(msg)
            except Exception as exc:               # one bad subscriber never mutes the rest
                logger.warning("CAN subscriber raised for %s: %r", ns, exc)

    # -- value codec (shared with UART so an MCU speaks ONE dialect) --------- #
    @staticmethod
    def _encode_value(value) -> bytes:
        from composeio.transport_uart import encode_value
        return encode_value(value)

    @staticmethod
    def _decode_value(data: bytes):
        from composeio.transport_uart import decode_value
        return decode_value(data)
