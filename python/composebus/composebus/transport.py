"""Transport abstraction layer.

DP-CIO-6: Transport is an implementation detail, not an architectural decision.
The same message format works identically over I2C, CAN, MQTT, HTTP, or in-process.
"""

from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable
import copy as _copy
import hashlib
import json as _json
import logging
import math
import re
import threading
import time

_log = logging.getLogger("composeio.transport")


class MessageType(Enum):
    STATE = "state"
    EVENT = "event"
    CONFIG_PUSH = "config_push"
    CONFIG_REQUEST = "config_request"
    HEARTBEAT = "heartbeat"
    DISCOVERY = "discovery"
    TIME_SYNC = "time_sync"
    BINDING = "binding"
    ACK = "ack"              # Code 8 — critical acknowledgement
    LOG_ENTRY = "log_entry"  # Code 9 — BP-EXT-LOG append-only entry


# ---------------------------------------------------------------------------
# Message type <-> binary wire code — THE ONE TABLE  [SPEC:CIO-BUS-PROTOCOL]
# ---------------------------------------------------------------------------
# Every framed substrate (UART, CAN, I2C) carries the type as a 4-bit code, and
# [BP-TYPE-CODES] allocates those codes exactly once. This dict IS that table in
# Python; transports import it, they do not restate it.
#
# WHY IT LIVES HERE AND NOT IN EACH TRANSPORT (2026-08-10). It used to live in
# each transport, and the copies drifted: transport_uart had 8 of 10 entries,
# transport_can had 2, services/can_mqtt_bridge had 5 — and all three ended in
# `.get(msg.type, 0)`, so an unlisted type was silently re-labelled STATE on the
# wire. A `type=ACK` message came back from a UART round-trip as a spurious
# STATE, and on CAN so did HEARTBEAT, DISCOVERY, CONFIG_PUSH and four others.
# `ack`=8 and `log_entry`=9 had been spec'd for months ([BP-TYPE-ACK],
# [BP-EXT-LOG]) and landed in the enum above; no fork ever got them. One table
# reused by reference is the only shape where adding a type is one edit.
MESSAGE_TYPE_WIRE_CODES: dict[MessageType, int] = {
    MessageType.STATE: 0,
    MessageType.EVENT: 1,
    MessageType.CONFIG_PUSH: 2,
    MessageType.CONFIG_REQUEST: 3,
    MessageType.HEARTBEAT: 4,
    MessageType.DISCOVERY: 5,
    MessageType.TIME_SYNC: 6,
    MessageType.BINDING: 7,
    MessageType.ACK: 8,
    MessageType.LOG_ENTRY: 9,
}
WIRE_CODE_MESSAGE_TYPES: dict[int, MessageType] = {
    v: k for k, v in MESSAGE_TYPE_WIRE_CODES.items()
}

#: Width of the type field on every binary transport. 4 bits — codes 0..15, of
#: which 0..9 are allocated and 10..15 are reserved ([BP-TYPE-CODES]).
WIRE_TYPE_CODE_BITS = 4
WIRE_TYPE_CODE_MASK = (1 << WIRE_TYPE_CODE_BITS) - 1


class UnmappedMessageType(ValueError):
    """A MessageType with no allocated wire code was handed to a binary encoder.

    Never silently downgraded to STATE: an ack or a heartbeat arriving as a
    state change is indistinguishable from a real one, which is precisely the
    defect this exception replaced ([BP-TYPE-CODES], no-silent-fallback).
    """


def wire_code_for_type(mtype: MessageType) -> int:
    """MessageType -> 4-bit wire code. RAISES rather than defaulting.

    Every member of `MessageType` is in the table (a test enforces exactly
    that), so this raise fires only when someone adds an enum member without
    allocating its code in the spec — which is the moment to fail, loudly, at
    the keyboard rather than a year later on a bus.
    """
    try:
        return MESSAGE_TYPE_WIRE_CODES[mtype]
    except KeyError:
        raise UnmappedMessageType(
            f"{mtype!r} has no wire code. Allocate one in [BP-TYPE-CODES] "
            f"(spec/01-composeio-bus-protocol.smd) and add it to "
            f"MESSAGE_TYPE_WIRE_CODES. Allocated: "
            f"{sorted((t.value, c) for t, c in MESSAGE_TYPE_WIRE_CODES.items())}"
        ) from None


class UnknownMessageTypeName(ValueError):
    """A wire `type` STRING that [BP-TYPE-CODES] never allocated.

    A `ValueError` subclass ON PURPOSE. `services/can_mqtt_bridge/bridge.py`
    and several transports already wrap `BusMessage.from_json` in
    `except (ValueError, KeyError, ...)` and COUNT the failure; sharpening the
    message must not change the class out from under them and turn a counted
    drop into a crash.
    """


#: WORDS THAT ARE REAL ComposeBus VOCABULARY BUT ARE NOT WIRE TYPES.
#:
#: Measured incident, 2026-08-15: six devices were sent a restart carrying
#: ``"type": "command"``. Every receiver refused it — `from_json` here, and
#: `bus_message_type_from_name()` in `cyd/src/bus_mqtt.cpp`, which walks the
#: same ten-entry table and returns early. The restart was a NO-OP on every
#: device on every substrate, and the only signal was six WARNING lines in one
#: host's journal.
#:
#: ⛔ THE WORD IS NOT A TYPO, WHICH IS EXACTLY WHY IT NEEDS A NAMED ENTRY HERE.
#: `state` vs `command` is genuine ComposeBus PROSE — the distinction between a
#: retained current value and an imperative that drives undo — used throughout
#: the specs. It was simply never allocated a wire code. The publisher reached
#: for the CONCEPT and typed it where the PROTOCOL VALUE goes.
#:
#: A bare "not a valid MessageType" invites the obvious wrong fix: adding
#: COMMAND to the enum. That would demand a [BP-TYPE-CODES] wire-code
#: allocation across Python, firmware and three substrates to express what
#: `state` already expresses. So the refusal names the substitute instead.
NON_WIRE_TYPE_WORDS: dict[str, str] = {
    # word -> the wire type that actually carries it
    "command": "state",
    "cmd": "state",
    "request": "state",
    "announcement": "state",
    "announce": "state",
    "value": "state",
    "telemetry": "state",
}


def message_type_for_name(name: "str | MessageType") -> MessageType:
    """Wire `type` string -> MessageType. RAISES, with a remedy, never guesses.

    Pass-through for a `MessageType`, so a caller that accepts ``str |
    MessageType`` needs no branch of its own.

    The whole value of this function over `MessageType(name)` is the MESSAGE.
    The bare enum raises ``'command' is not a valid MessageType``, which is
    true, unactionable, and points a reader straight at the one fix that must
    not be made.
    """
    if isinstance(name, MessageType):
        return name
    try:
        return MessageType(name)
    except ValueError:
        pass
    allocated = ", ".join(sorted(t.value for t in MessageType))
    substitute = NON_WIRE_TYPE_WORDS.get(str(name).strip().lower())
    if substitute:
        raise UnknownMessageTypeName(
            f"{name!r} is ComposeBus PROSE, not a wire type. The state/command "
            f"distinction is real vocabulary, but [BP-TYPE-CODES] "
            f"(spec/01-composeio-bus-protocol.smd) allocates exactly ten wire "
            f"values and {name!r} is not one of them — so EVERY receiver "
            f"refuses it, on every substrate, silently from the publisher's "
            f"point of view. Use {substitute!r}. "
            f"⛔ Do NOT add it to MessageType: a new type costs a wire-code "
            f"allocation in Python, in cyd/src/bus_wire_codes.h and in three "
            f"substrates, to express what {substitute!r} already expresses. "
            f"Allocated: {allocated}."
        ) from None
    raise UnknownMessageTypeName(
        f"{name!r} is not a ComposeBus wire type. [BP-TYPE-CODES] "
        f"(spec/01-composeio-bus-protocol.smd) allocates exactly these ten and "
        f"nothing may be added without a wire-code allocation: {allocated}."
    ) from None


def message_type_for_wire_code(code: int) -> MessageType | None:
    """4-bit wire code -> MessageType, or None if the code is unallocated.

    None, not a default. An unallocated code (10..15, or one a newer peer was
    taught) means this build cannot know what the frame is; the caller must log
    it and DROP the frame. Guessing STATE invents traffic that never happened.
    """
    return WIRE_CODE_MESSAGE_TYPES.get(code & WIRE_TYPE_CODE_MASK)


# ---------------------------------------------------------------------------
# Arbitration PRIORITY — [BP-WIRE-PRIORITY], ratified by David 2026-08-13
# ---------------------------------------------------------------------------
# Three bits, eight tiers, 0 most urgent. It rides in the top three bits of the
# CAN arbitration id ([BP-CAN-ID] v2) where a numerically LOWER id wins the bus.
# It is SENDER-SIDE ONLY: nothing decodes it, nothing routes on it, and a
# receiver that read it would be reading the sender's opinion of itself.
#
# WHY IT EXISTS. Until this table, `ns_hash` occupied the top 16 bits of the id,
# so arbitration priority was a pseudo-random function of the namespace NAME.
# `throttle/left` (0x03F6) won everything by luck; `_device/board-005301/config`
# (0x664D) outranked `_device/board-005302/config` (0xAE38) — two transfers of
# identical role and urgency, ranked by a MAC suffix; `shields` (0xCC50) was the
# lowest-priority thing on the bus. Renaming a signal silently re-ranked it.
#
# TIERS ARE NAMED BY URGENCY CLASS, NOT BY EXAMPLE. David's correction to an
# earlier draft that mixed namespaces and types into one flat list: "a tier named
# by example goes stale the moment someone adds a namespace; a tier named by its
# class tells you where the new thing goes."
#
#   0  alarm                  — a human reacts; late is *wrong*
#   1  live control           — closed loop, lag is visible
#   2  transaction control    — terminates something; must not be starved by
#                               the thing it terminates
#   3  time sync              — small, and its value IS its timeliness
#   4  liveness & coordination
#   5  live telemetry         — late is stale, not wrong        (THE DEFAULT)
#   6  display state
#   7  bulk                   — nothing functional may live here
#
# THE ASSIGNMENT RULE: control-plane messages take their tier from their TYPE;
# application data (nearly all of which is STATE/EVENT) takes it from its
# NAMESPACE. A new namespace is placed by asking *which class is this*, never
# *what is it like*.
#
# Test for any future placement: if this message were 30 ms late, would a player
# notice — and notice it as a bug, or as the game?
PRIORITY_BITS = 3
PRIORITY_MASK = (1 << PRIORITY_BITS) - 1

PRIORITY_ALARM = 0
PRIORITY_LIVE_CONTROL = 1
PRIORITY_TRANSACTION = 2
PRIORITY_TIME_SYNC = 3
PRIORITY_LIVENESS = 4
PRIORITY_TELEMETRY = 5
PRIORITY_DISPLAY = 6
PRIORITY_BULK = 7

#: The tier an application namespace gets when NO rule names it.
#:
#: A DEFAULT, NOT A FAILURE, and deliberately not the most urgent one. An
#: unlisted namespace is placed at "live telemetry" — below every control-plane
#: tier (2, 3, 4), so a namespace nobody has classified can never starve an ACK,
#: a TIME_SYNC or a HEARTBEAT, and above the bulk floor so it is not silently
#: buried either. `dradis/*` is the ratified example of this class and is
#: therefore deliberately ABSENT from the rules below: it lands here by rule. A
#: rule that restates the default is the kind of list that goes stale.
DEFAULT_PRIORITY = PRIORITY_TELEMETRY

#: TYPE -> tier, for the control plane only. A type mapped here takes its tier
#: from this table REGARDLESS of namespace. STATE and EVENT are absent on
#: purpose — they are application data and are placed by namespace.
MESSAGE_TYPE_PRIORITY: dict[MessageType, int] = {
    MessageType.ACK: PRIORITY_TRANSACTION,
    MessageType.CONFIG_REQUEST: PRIORITY_TRANSACTION,
    MessageType.TIME_SYNC: PRIORITY_TIME_SYNC,
    MessageType.HEARTBEAT: PRIORITY_LIVENESS,
    MessageType.DISCOVERY: PRIORITY_LIVENESS,
    MessageType.BINDING: PRIORITY_LIVENESS,
    MessageType.CONFIG_PUSH: PRIORITY_BULK,
    MessageType.LOG_ENTRY: PRIORITY_BULK,
}

#: NAMESPACE -> tier, as an ORDERED RULE LIST, not a lookup of every namespace.
#:
#: A pattern ending in `/` matches by PREFIX (the whole family); any other
#: pattern is an exact namespace. First match wins, so order is meaningful.
#: The firmware evaluates the same table with the same rule (bus_wire_codes.h,
#: generated and parity-tested), which is why the matcher is prefix/exact rather
#: than fnmatch — an MCU must be able to run it byte-for-byte identically.
#:
#: KEEP TIER 0 NEARLY EMPTY. If everything is urgent, nothing is.
NAMESPACE_PRIORITY_RULES: tuple[tuple[str, int], ...] = (
    ("alert_status", PRIORITY_ALARM),
    ("shields", PRIORITY_ALARM),
    ("alarm/", PRIORITY_ALARM),
    ("emergency/", PRIORITY_ALARM),
    ("throttle/", PRIORITY_LIVE_CONTROL),
    ("helm/", PRIORITY_LIVE_CONTROL),
    ("control/", PRIORITY_LIVE_CONTROL),
    # `_device/` IS THE CONTROL PLANE WEARING A NAMESPACE.
    #
    # MESSAGE_TYPE_PRIORITY already lifts a typed HEARTBEAT to the liveness
    # tier, but this fleet's C++ boards publish liveness as a STATE on
    # `_device/<id>/heartbeat` (announce.cpp), and STATE is deliberately absent
    # from the type table because it is application data. So the one message
    # class that says "this board still exists" was arbitrating in the
    # TELEMETRY pool, behind every gauge reading on the segment — and on a
    # loaded CAN bus that is precisely the traffic that loses, which would make
    # a healthy board look dead exactly when the bus is busy. The same applies
    # to `_device/<id>/restart`: a command you send to a wedged board should
    # not queue behind its telemetry.
    ("_device/", PRIORITY_LIVENESS),
    ("_app/", PRIORITY_DISPLAY),
)

#: Tiers a device DECLARED for its own namespaces, which beat the rule list.
#:
#: This is the seam workstream 0 plugs into: because a tier is a property of a
#: semantic class rather than of a name, a device announcing a namespace can
#: announce its tier too — so the assignment travels WITH the thing instead of
#: living in a table someone has to remember to maintain. Empty by default; the
#: rules above are the fallback, not the registry.
_declared_priority: dict[str, int] = {}


def register_namespace_priority(namespace: str, tier: int) -> None:
    """Declare the arbitration tier for a namespace (announcement path).

    Raises on an out-of-range tier rather than masking it: a tier of 9 masked to
    1 would silently promote bulk traffic above the control plane.
    """
    if not isinstance(tier, int) or not (0 <= tier <= PRIORITY_MASK):
        raise ValueError(
            f"priority tier {tier!r} for {namespace!r} is outside 0..7 "
            f"([BP-WIRE-PRIORITY]); 0 is most urgent, 7 is bulk")
    _declared_priority[namespace] = tier


def clear_declared_priorities() -> None:
    """Drop every declared tier. For tests and for a bus re-announce cycle."""
    _declared_priority.clear()


def priority_for_namespace(namespace: str) -> int:
    """Namespace -> tier, by rule, with a default. NEVER raises.

    An unlisted namespace gets `DEFAULT_PRIORITY`. That is the whole point of
    making this a rule instead of a list: a namespace nobody anticipated must
    get a sane tier, not an exception on a wire.
    """
    declared = _declared_priority.get(namespace)
    if declared is not None:
        return declared
    for pattern, tier in NAMESPACE_PRIORITY_RULES:
        if pattern.endswith("/"):
            if namespace.startswith(pattern):
                return tier
        elif namespace == pattern:
            return tier
    return DEFAULT_PRIORITY


def priority_for(namespace: str, mtype: MessageType) -> int:
    """(namespace, type) -> the 3-bit arbitration tier. NEVER raises.

    THE RULE, in one line: the control plane is placed by its TYPE, application
    data by its NAMESPACE. A CONFIG_PUSH of `alert_status` is still bulk — the
    urgency belongs to the transfer, not to the name it happens to carry.
    """
    tier = MESSAGE_TYPE_PRIORITY.get(mtype)
    if tier is not None:
        return tier
    return priority_for_namespace(namespace)


class UnserialisableValue(TypeError):
    """A message field JSON cannot represent, named at the point of framing.

    A `TypeError` subclass on purpose, so every existing `except TypeError`
    around a publish still catches it — this makes the failure LEGIBLE, it does
    not move it.

    THE DEFECT IT REPLACES (2026-08-12, blocker F2 of the fleet plan).
    `to_json()` put whatever was in `value` straight into `val`, so a
    CONFIG_PUSH — whose value is a chunk of OPAQUE BYTES with its own internal
    framing — reached `json.dumps` inside `transport_mqtt.publish` and raised a
    bare `TypeError: Object of type bytes is not JSON serializable`, attributed
    to whichever call site happened to serialise it, naming neither the
    namespace, nor the field, nor the reason. The transfer simply did not
    traverse the bridge, in either direction, and nothing said which message
    died.

    WHAT THIS IS *NOT*: a licence to base64 the value. Doing that would give the
    head and the leaf two different ideas of what a config frame is, for one
    substrate's convenience — a fork of the wire format, which is the class of
    mistake [BP-TYPE-CODES] and [BP-CAN-ID-DIVERGENCE] each cost this repo a
    week. Opaque bytes belong on a FRAMED substrate (UART, CAN) where the value
    goes on the wire verbatim; over a JSON substrate they belong behind a
    `bus://` reference (DP-CIO-18).
    """


#: Types `json.dumps` can represent with no encoder. `bytes` is deliberately
#: absent — that absence IS the check.
_JSON_SCALARS = (str, int, float, bool)


def _assert_json_serialisable(value, field: str, namespace: str,
                              mtype: "MessageType", _path: str = "") -> None:
    """Raise `UnserialisableValue` NAMING the field, or return.

    Walks containers, because a chunk hidden in `data["frame"]` fails exactly as
    badly as one in `val` and "somewhere in this message" is not a diagnosis.
    The walk is O(size) and only over containers; bus values are overwhelmingly
    scalars, which exit on the first isinstance.
    """
    if value is None or isinstance(value, _JSON_SCALARS):
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_json_serialisable(v, field, namespace, mtype,
                                      f"{_path}[{k!r}]")
        return
    if isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _assert_json_serialisable(v, field, namespace, mtype,
                                      f"{_path}[{i}]")
        return

    where = f"{field}{_path}"
    if isinstance(value, (bytes, bytearray, memoryview)):
        n = len(bytes(value))
        raise UnserialisableValue(
            f"{namespace}: field {where!r} holds {n} RAW BYTES and this "
            f"transport serialises to JSON, which has no byte type. "
            f"({mtype.value} message.) Opaque binary — a "
            f"[SPEC:CXC-CONFIG-BUS] chunk is the case this was written for — "
            f"must ride a FRAMED substrate (UARTTransport, CANTransport), "
            f"where the value goes on the wire verbatim; over a JSON substrate "
            f"reference it by `bus://` URL instead (DP-CIO-18). It is NOT "
            f"base64'd here: that would make two substrates disagree about "
            f"what a frame is.")
    raise UnserialisableValue(
        f"{namespace}: field {where!r} holds a {type(value).__name__}, which "
        f"JSON cannot represent. ({mtype.value} message.) Convert it at the "
        f"publisher, where the type is known — `json.dumps` would raise the "
        f"same refusal without naming the message.")


# ---------------------------------------------------------------------------
# composebus 0.1.6: the gateway identity and the envelope field rules
# ([SPEC:BUS-GATEWAY-IDENTITY], IF-BUS-KERNEL-EXTENSIONS, IF-GATEWAY-IDENTITY)
# ---------------------------------------------------------------------------

#: The gw rule: 1 to 8 characters from [a-z0-9-] ([REQ-GW-FIELD-FORMAT]).
GW_MAX_LEN = 8
_GW_RULE = re.compile(r"[a-z0-9-]{1,%d}" % GW_MAX_LEN)
_GW_RULE_TEXT = f"1 to {GW_MAX_LEN} characters from [a-z0-9-]"


def check_gateway_id(gw) -> str:
    """Return `gw` when it obeys the gw rule, else raise ValueError naming the
    rule (1 to 8 characters from `[a-z0-9-]`). "" is refused: an unset gw is
    not a gateway id ([REQ-GW-FIELD-FORMAT])."""
    if not isinstance(gw, str) or _GW_RULE.fullmatch(gw) is None:
        raise ValueError(
            f"gateway id {gw!r} breaks the gw rule: {_GW_RULE_TEXT}")
    return gw


def _is_number(value) -> bool:
    """An int or a float, not a bool, and finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _check_envelope_fields(gw, ttl_ms, present_at) -> None:
    """The kernel's refusal of a malformed gw, ttl_ms or present_at
    ([REQ-GW-FIELD-FORMAT], [REQ-ENVELOPE-TTL-MS], [REQ-ENVELOPE-PRESENT-AT]).
    Raises ValueError naming the field."""
    if not isinstance(gw, str):
        raise ValueError(
            f"gw must be a str ({_GW_RULE_TEXT}, or \"\" when unset), "
            f"got {type(gw).__name__} {gw!r}")
    if gw and _GW_RULE.fullmatch(gw) is None:
        raise ValueError(f"gw {gw!r} breaks the gw rule: {_GW_RULE_TEXT}")
    if ttl_ms is not None and (
            isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int)
            or ttl_ms < 0):
        raise ValueError(
            f"ttl_ms must be a non-negative int or absent, got {ttl_ms!r}")
    if present_at is not None and not _is_number(present_at):
        raise ValueError(
            f"present_at must be a finite number (not a bool) or absent, "
            f"got {present_at!r}")


@dataclass
class BusMessage:
    """A message on the ComposeIO bus.

    DP-CIO-18: 256 bytes is a GUIDELINE for the serialized JSON envelope, not a
    contract. The hard limit is each link's `max_payload_bytes`
    (`composebus.transport_contract.LinkDeclaration`), which a sender checks
    against the message's size in that link's own encoding
    (`Transport.encoded_size`). A gw of 8 characters adds 18 bytes to the JSON
    envelope ([REQ-GW-ENVELOPE-LENGTH]). Large payloads are referenced by URL,
    never inline.
    """
    namespace: str
    type: MessageType
    value: Any = None
    source: str = ""
    timestamp: float = field(default_factory=time.time)
    scope: str = "auto"
    sequence: int = 0

    # Optional fields for specific message types
    event_type: str = ""  # For EVENT messages
    data: dict = field(default_factory=dict)  # For EVENT/DISCOVERY messages

    # --- RECEIVE-SIDE ANNOTATIONS. Not serialised; see `to_json`. -----------
    # These describe how a message ARRIVED, not what a publisher said, so they
    # are set by the receiving transport and never travel outward. That split
    # is deliberate: freshness is a RECEIVER-side property precisely because the
    # fleet has no shared time base.
    #
    #: True when the broker delivered this as a RETAINED message — i.e. it was
    #: published before this subscriber existed. A retained value is a
    #: perfectly good value; what it is not is EVIDENCE OF A LIVE PUBLISHER.
    retained: bool = False
    #: Age in seconds at the moment of receipt, or None for UNKNOWN.
    #:
    #: `None` IS NOT `0.0` AND THE DIFFERENCE IS THE WHOLE POINT. A retained
    #: message carries no age of its own and a receiver's counter starts at
    #: RECEIPT, so a three-day-old value looks brand new exactly when a
    #: subscriber is least able to notice. MQTT 5's Message Expiry Interval is
    #: decremented BY THE BROKER, so `age = published_expiry - remaining`
    #: needs no clock agreement between publisher and subscriber. When that
    #: information is absent (a 3.1.1 peer, an older publisher), the age is
    #: genuinely unknown and must say so — reporting 0.0 would present an
    #: undatable value as fresh, which is the precise lie retain must not tell.
    age_s: float | None = 0.0
    #: The subscriptions of the receiving bus this copy is FOR: a frozenset of
    #: exact names and patterns, or None for all of them (every transport that
    #: hands over one copy per message). A transport that receives one copy per
    #: matching subscription (MQTT 5, routed by subscription identifier) names
    #: the subscriptions of the filters the copy was sent for, so the bus hands
    #: it to exactly their subscribers: a retained value sent for a NEW
    #: subscription reaches only that subscription's subscribers.
    delivered_for: frozenset | None = field(default=None, compare=False,
                                            repr=False)
    #: False on a copy that serves only `delivered_for`. The bus's consumers
    #: that belong to no one subscription (the freshness receiver, events,
    #: on_message monitors) take the ONE copy of a publish its transport marks
    #: True, so overlapping subscriptions do not hand them a publish twice.
    for_bus: bool = field(default=True, compare=False, repr=False)

    # --- SEND-SIDE DELIVERY HINT. Not serialised; see `to_json`. ------------
    #: False = DO NOT HOLD: a transport that would otherwise hold this message
    #: in a queue while its link is down (MQTT's pre-connect `_pending`, the
    #: peer link's replay buffer) DROPS it instead, and counts the drop. For a
    #: periodic message that is worthless once stale: a liveness beat or a
    #: `_bus/time` tick flushed late is not late news, it is a FALSE one,
    #: because a receiver ages a message from its ARRIVAL ([CXC-FRESH-MONOTONIC]).
    #: The next tick replaces it. Set by the bus from the namespace's declared
    #: `hold` (`Namespace.hold`), so a transport needs to know nothing about
    #: namespaces or heartbeats; a publisher may also set it on one message.
    #: Like the receive-side annotations above it describes delivery, not
    #: content, so it never travels on the wire.
    hold: bool = True

    # --- SEND-SIDE RETAIN HINT. Not serialised; see `to_json`. -------------
    #: False = DO NOT RETAIN: a transport that keeps a last value for late
    #: joiners (MQTT's broker retain, and the transport's own reassert cache
    #: after a reconnect) must not keep this one. Set by the bus from the
    #: namespace's declared `command` (`Namespace.command`) so a transport
    #: needs to know nothing about namespaces. A COMMAND is not state: a late
    #: joiner that is handed the last command ACTS on it again, which is one
    #: print job printed twice ([CXC-CBK-COMMAND-NAMESPACE]). Like `hold`, it
    #: describes delivery, not content, so it never travels on the wire; a
    #: transport that predates it reads it with a default of True.
    retain: bool = True

    # --- composebus 0.1.6 ENVELOPE FIELDS (serialised only when set) -------
    #: The id of the bus bridge that last forwarded this message: "" when unset,
    #: otherwise 1 to 8 characters from [a-z0-9-] ([REQ-GW-FIELD-FORMAT]). The
    #: bridge itself comes in a later version; this one has only the field.
    #: Replaced per hop, never appended (`with_gateway`).
    gw: str = ""
    #: A command's remaining lifetime in milliseconds, None when absent
    #: ([REQ-ENVELOPE-TTL-MS]). A non-negative int.
    ttl_ms: int | None = None
    #: The bus time (the `_bus/time` base, unix seconds) at which the message
    #: should take effect, None when absent = now ([REQ-ENVELOPE-PRESENT-AT]).
    #: 0.1.6 reserves the field and does not schedule.
    present_at: float | None = None

    # --- composebus 0.1.6 LOCAL ARRIVAL FIELDS. Never serialised. ----------
    #: `<transport_id>` or `<transport_id>:<detail>`, written by the RECEIVING
    #: bus from the connector the message entered through, "" on a local
    #: publish ([REQ-BUS-MESSAGE-ARRIVAL-FIELDS], [REQ-BUS-ARRIVAL-STAMP]).
    arrived_via: str = ""
    #: True when the receiving transport heard the frame from a gateway node id
    #: (the CAN transport, ids 12 to 15). `is_relayed` reads it.
    via_gateway: bool = False
    #: The publishing bus's private loopback token, set by that bus on its own
    #: local publish so it can recognise the copy its own local connector hands
    #: back ([REQ-BUS-ARRIVAL-STAMP]). Opaque, local, never serialised.
    loopback_token: Any = field(default=None, compare=False, repr=False)
    #: The publishing bus's bus-wide publish order: set by that bus at every
    #: local publish (forward included) from one monotonic counter, a Python
    #: int that never wraps; None on a message no bus here published. LOCAL,
    #: like loopback_token: never serialised, never read from the wire, and
    #: cleared on arrival at another bus. Unlike seq, which is per (source,
    #: namespace), it orders ALL of one bus's publishes, which is what
    #: composeio's RetainedReassert needs to tell "newer" inside its own-publish
    #: window ([REQ-SEQ-FIELD-AT-BRIDGE]; a ripple of [REQ-SEQ-FIELD-AT-BRIDGE]).
    publish_ordinal: int | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        _check_envelope_fields(self.gw, self.ttl_ms, self.present_at)

    def to_json(self) -> dict:
        """Serialize to JSON-compatible dict (MQTT/local/simulator transport).

        Raises `UnserialisableValue` — a named `TypeError` — for a value JSON
        cannot carry, HERE, naming the namespace and the field, rather than
        letting `json.dumps` raise a bare `TypeError` at whichever call site
        happens to serialise the result.
        """
        _assert_json_serialisable(self.value, "val", self.namespace, self.type)
        if self.data:
            _assert_json_serialisable(self.data, "data", self.namespace,
                                      self.type)
        msg = {
            "ns": self.namespace,
            "type": self.type.value,
            "src": self.source,
            "ts": self.timestamp,
            "scope": self.scope,
            "seq": self.sequence,
        }
        if self.value is not None:
            msg["val"] = self.value
        if self.event_type:
            msg["evt"] = self.event_type
        if self.data:
            msg["data"] = self.data
        if self.gw:
            msg["gw"] = self.gw
        if self.ttl_ms is not None:
            msg["ttl_ms"] = self.ttl_ms
        if self.present_at is not None:
            msg["present_at"] = self.present_at
        return msg

    @staticmethod
    def from_json(d: dict) -> BusMessage:
        """Deserialize from JSON dict.

        An unallocated `type` raises `UnknownMessageTypeName` (a `ValueError`),
        NAMING THE NAMESPACE. The 2026-08-15 restart incident produced six log
        lines that each named a topic and an enum error, and correlating them
        into "one publisher, one wrong word" was hand work.
        """
        try:
            mtype = message_type_for_name(d["type"])
        except UnknownMessageTypeName as e:
            raise UnknownMessageTypeName(
                f"{d.get('ns', '<no ns>')}: {e}") from None
        return BusMessage(
            namespace=d["ns"],
            type=mtype,
            value=d.get("val"),
            source=d.get("src", ""),
            timestamp=d.get("ts", 0),
            scope=d.get("scope", "auto"),
            sequence=d.get("seq", 0),
            event_type=d.get("evt", ""),
            data=d.get("data", {}),
            # A sender that REPLAYS a value says so on the wire (the WebSocket connector's replay
            # sets `retained`); `to_json` never writes it, so a live message reads False. MQTT sets
            # the field again from the broker's own flag after this call.
            retained=bool(d.get("retained", False)),
            # 0.1.6 envelope fields. An absent key reads as unset; a value that
            # breaks its rule raises ValueError naming the field (from
            # `__post_init__`), which every receiving transport counts as
            # malformed ([REQ-TRANSPORT-MALFORMED-ENVELOPE]).
            gw=d.get("gw", ""),
            ttl_ms=d.get("ttl_ms"),
            present_at=d.get("present_at"),
        )

    def size_estimate(self) -> int:
        """Rough estimate of serialized size in bytes."""
        import json
        return len(json.dumps(self.to_json()))


def with_gateway(msg: BusMessage, gw: str) -> BusMessage:
    """A new BusMessage equal to `msg` in every field except `gw`, which is set
    after `check_gateway_id`; its data dict is copied one level deep. A second
    call REPLACES the value, never appends: the field is of constant size, not
    a path ([REQ-GW-FIELD-REPLACED-PER-HOP]). source, sequence, ttl_ms and
    present_at are carried unchanged ([REQ-SOURCE-FIELD-OF-FORWARDED],
    [REQ-WITH-GATEWAY-SEQUENCE])."""
    gw = check_gateway_id(gw)
    out = _copy.copy(msg)
    out.gw = gw
    out.data = dict(msg.data) if msg.data else {}
    reset_delivery_marks(out)
    return out


def reset_delivery_marks(msg: BusMessage) -> BusMessage:
    """Clear `delivered_for` and `for_bus` on `msg` (a copy about to be sent on) and return it.

    The two marks say which subscriptions of the RECEIVING bus a copy is for, so they mean
    something only on the bus whose transport set them. A copy that one bus sends, relays or
    forwards is a new delivery for every subscriber of the next bus: it leaves with
    `delivered_for` None (for all) and `for_bus` True. Every re-send path calls this
    (`ComposeIOBus._send_message`, `ComposeIOBus.forward`, `with_gateway`)."""
    msg.delivered_for = None
    msg.for_bus = True
    return msg


def is_relayed(msg) -> bool:
    """True when `msg` was relayed: its gw is set, the receiving transport set
    `via_gateway` (a CAN frame from a gateway node id), or its data holds the
    legacy mark `relayed` True, which a 0.1.5 or third-party writer may still
    set. It never parses a transport id ([REQ-RELAYED-DETERMINATION]). The one
    predicate; composeio.peer re-exports it."""
    if getattr(msg, "gw", ""):
        return True
    if getattr(msg, "via_gateway", False) is True:
        return True
    data = getattr(msg, "data", None)
    return isinstance(data, dict) and bool(data.get("relayed"))


def gateway_id_for_app(app_id: str) -> str:
    """An app's bridge id, derived from its app id: the one place the
    derivation lives ([REQ-GW-ID-FROM-APP-ID]). The bus bridge that will use
    it comes in a later version.

    Lowercase; map each `_` to `-`; drop every other character outside
    `[a-z0-9-]`. 8 characters or fewer is the id. Longer: its first 5
    characters then the first 3 lowercase hex digits of the SHA-256 of the
    ORIGINAL app id's UTF-8 bytes. An app id that maps to "" raises ValueError.
    """
    if not isinstance(app_id, str):
        raise ValueError(f"app id must be a str, got {app_id!r}")
    mapped = "".join(
        c for c in app_id.lower().replace("_", "-")
        if c in "abcdefghijklmnopqrstuvwxyz0123456789-")
    if not mapped:
        raise ValueError(
            f"app id {app_id!r} maps to an empty bridge id: it holds no "
            f"character of [a-z0-9_-] after lowercasing")
    if len(mapped) > GW_MAX_LEN:
        digest = hashlib.sha256(app_id.encode("utf-8")).hexdigest()
        mapped = mapped[:5] + digest[:3]
    return check_gateway_id(mapped)


def namespace_hash(name: str) -> int:
    """The 16-bit namespace hash, CRC-16/CCITT-FALSE: a pure function, the one
    the CAN id, the UART frame and the CAN bridge share
    ([REQ-CAN-HASH-COLLISION-SEND]). `fx/882` and `fx/5460` both give 0xd6cb."""
    crc = 0xFFFF
    for byte in name.encode("ascii"):
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc = crc << 1
            crc &= 0xFFFF
    return crc


def claim_namespace_hash(table: dict, name: str) -> str:
    """Claim `name`'s 16-bit hash in `table` (hash -> name).

    Returns "new" (recorded), "known" (already this name's) or "collision"
    (held by another name: the table is NOT changed, the incumbent keeps the
    hash). Never raises for a collision ([REQ-CAN-HASH-COLLISION-SEND],
    [REQ-CAN-HASH-COLLISION-SUBSCRIBE]). The caller counts and logs it."""
    h = namespace_hash(name)
    incumbent = table.get(h)
    if incumbent is None:
        table[h] = name
        return "new"
    if incumbent == name:
        return "known"
    return "collision"


#: The verdicts of a receiver's sequence check ([REQ-SEQ-RECEIVER-CHECK]).
SEQ_VERDICTS = ("unchecked", "first", "ok", "gap", "duplicate", "reordered",
                "restart")
_SEQ_MOD = 1 << 32
_SEQ_HALF = 1 << 31


class SeqChecker:
    """The receiver's check of the kernel seq, per (source, namespace)
    ([REQ-SEQ-RECEIVER-CHECK]).

    `observe(source, namespace, seq, kind="event") -> (verdict, missing)`.
    Only events and commands are checked (`kind` "event" or "command"; a
    command is a message on a namespace declared with `declare_command`);
    any other kind, and any seq 0 (no sequence), is "unchecked". Seqs compare
    as PLAIN unsigned 32-bit values, not by modular distance: a step forward of
    1 is "ok", a larger step forward a "gap" of step - 1, the same seq
    "duplicate", a step backward of at most 2^31 "reordered" and a larger one
    "restart" (so a 32-bit wrap reads as one restart). `missing` is 0 for
    every verdict but "gap". Two pairs never affect each other. Never raises.

    When several threads publish one name under one source, their messages can
    leave out of the order of their numbers, and read here as a gap and then as
    "reordered" although none is lost.
    """

    CHECKED_KINDS = frozenset({"event", "command"})

    def __init__(self) -> None:
        self._last: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def observe(self, source: str, namespace: str, seq: int,
                kind: str = "event") -> tuple[str, int]:
        kind_name = getattr(kind, "value", kind)
        if kind_name not in self.CHECKED_KINDS:
            return ("unchecked", 0)
        try:
            seq = int(seq) % _SEQ_MOD
        except (TypeError, ValueError):
            return ("unchecked", 0)
        if seq == 0:
            return ("unchecked", 0)
        key = (source, namespace)
        with self._lock:
            last = self._last.get(key)
            if last is None:
                self._last[key] = seq
                return ("first", 0)
            if seq == last:
                return ("duplicate", 0)
            if seq > last:
                self._last[key] = seq
                step = seq - last
                return ("ok", 0) if step == 1 else ("gap", step - 1)
            back = last - seq
            if back <= _SEQ_HALF:
                return ("reordered", 0)
            self._last[key] = seq
            return ("restart", 0)

    def forget(self, source: str, namespace: str) -> None:
        with self._lock:
            self._last.pop((source, namespace), None)


def pattern_matches(pattern: str, namespace: str) -> bool:
    """Trailing-glob match: 'p/*' matches 'p' and 'p/...'; '*' matches all.
    An exact (non-pattern) *pattern* matches only itself. The bus's one
    pattern grammar ([CXC-FL-PATTERN]); `composebus.bus` re-exports it."""
    if pattern == "*":
        return True
    if pattern.endswith("/*"):
        prefix = pattern[:-2]
        return namespace == prefix or namespace.startswith(prefix + "/")
    return namespace == pattern


def _is_wildcard(pattern: str) -> bool:
    return pattern == "*" or pattern.endswith("/*")


#: What a refusal of a transport's id tells its author to do.
_OWN_ID_ADVICE = ("pass it to the constructor (a subclass with its own __init__ hands it on: "
                  "super().__init__(transport_id=...)), or set `kind` on the class")


def _check_transport_id(tid) -> str:
    """A transport_id: a non-empty str with no `:`, since the
    actuation guard splits arrived_via at the first `:` ([REQ-TRANSPORT-ID])."""
    if not isinstance(tid, str) or not tid:
        raise ValueError(f"transport_id must be a non-empty str, got {tid!r}")
    if ":" in tid:
        raise ValueError(
            f"transport_id {tid!r} contains ':', which arrived_via reserves as the "
            f"separator between a transport id and its detail")
    return tid


class Transport(ABC):
    """Abstract transport binding.

    THE DO-NOT-HOLD MARK ([BLOCK-TRANSPORT-MQTT], spec 49). A transport that
    keeps a hold or pending queue for messages sent while its link is down MUST
    honour `BusMessage.hold`: a message with `hold=False` is DROPPED, not
    queued, while the link is down, and the drop is counted in the transport's
    existing drop/health counter where it has one. An ordinary message
    (`hold=True`, the default) is held and flushed exactly as before. The mark
    is generic: a transport never asks WHY a message is not to be held, and
    carries no heartbeat- or time-specific logic. A transport with no queue
    has nothing to honour.

    SELF-ECHO ([CXC-PS-NO-SELF-ECHO]). `echoes_own_sends` is True unless a
    transport PROMISES that a message the bus sends through it is never handed
    back to that bus's own subscribers by the substrate (MQTT with the v5
    `noLocal` subscription option). The default is True: a transport that says
    nothing is assumed to loop back, and the bus keeps its bounded memory of
    what it sent to recognise the echo. A transport sets False only when it can
    guarantee it, and the bus then keeps no memory for it at all.
    """

    echoes_own_sends: bool = True

    #: The class's kind, from which `transport_id` defaults
    #: ([REQ-TRANSPORT-ID]). `transport` on the base; each transport's owner
    #: states its own (`inproc` for LocalTransport).
    kind: str = "transport"

    def __init__(self, *, transport_id: str | None = None) -> None:
        """`transport_id` sets this transport's id on its bus; the default is
        the class's `kind`. An id containing `:` raises ValueError. A subclass
        that does not call this keeps the default id."""
        if transport_id is not None:
            self._transport_id = _check_transport_id(transport_id)

    @property
    def transport_id(self) -> str:
        """This transport's id on its bus, read-only, unique among the
        transports attached to one bus: the `<transport_id>` of arrived_via and
        the id the actuation guard matches ([REQ-TRANSPORT-ID])."""
        tid = self.__dict__.get("_transport_id")
        return tid if tid is not None else type(self).kind

    @transport_id.setter
    def transport_id(self, value) -> None:
        raise AttributeError(f"transport_id is read-only, so it can't be set to {value!r}; "
                             f"to give a transport its own id, {_OWN_ID_ADVICE}")

    def allows(self, name: str, peer_id: str | None = None) -> bool:
        """This transport's consent to drive the actuator `name` on its bus.
        The base allows nothing: unknown is never read as safe. A transport
        that gives consent overrides this from its own table, which the bus
        never reads ([REQ-BUS-ATTACHMENT-REGISTRY])."""
        return False

    def has_session(self, peer_id: str | None) -> bool:
        """True on the base; a transport with sessions (PeerHub) overrides it
        so a guard can tell a session that has gone."""
        return True

    def on_attach(self, bus) -> None:
        """Called by a bus once each time it registers this transport, after
        the attachment snapshot that holds it is in place. The base does
        nothing. It is how a transport learns the bus it is attached to; an
        exception it raises is logged by the bus and does not undo the attach."""
        return None

    def encoded_size(self, message: BusMessage) -> int:
        """The message's size in this transport's own encoding: on the base,
        the length of its serialised JSON bytes. A transport with its own
        encoding (CAN) overrides it ([REQ-CAN-OVERSIZE-STATE])."""
        return len(_json.dumps(message.to_json()).encode("utf-8"))

    @abstractmethod
    def send(self, message: BusMessage):
        """Send a message to the bus."""

    @abstractmethod
    def subscribe(self, namespace: str, callback: Callable[[BusMessage], None]):
        """Subscribe to messages on a namespace."""

    @abstractmethod
    def subscribe_all(self, callback: Callable[[BusMessage], None]):
        """Subscribe to ALL messages on this transport (wildcard).

        Used by bus._wire_transport_incoming() to dispatch incoming
        messages to namespace subscribers. Every concrete transport
        must implement this.
        """

    @abstractmethod
    def unsubscribe(self, namespace: str, callback: Callable[[BusMessage], None]):
        """Unsubscribe from a namespace."""

    def subscribe_pattern(self, pattern: str):
        """Ask the transport to RECEIVE traffic for every namespace matching
        a trailing-glob pattern ('prefix/*' or '*') — [CXC-FL-PATTERN].

        Delivery still flows through subscribe_all() dispatch; this call
        only widens what arrives.  Default: no-op — in-process transports
        (Local) already carry everything, and transports without a native
        wildcard simply cannot widen (documented degradation: pattern
        subscribers then see only namespaces this bus already exchanges).
        MQTT overrides with its native '#' wildcard.
        """
        return None

    def do_not_retain(self, namespace: str) -> None:
        """Tell the transport that `namespace` is a COMMAND ([CXC-CBK-COMMAND-
        NAMESPACE]) and must not be kept for replay: forget any last value it
        holds for it (an MQTT reconnect re-assert cache, a CAN bridge's
        synthesized retain) and keep none from now on. The bus calls this when
        a namespace is declared a command, including when that happens AFTER
        its first publish. `BusMessage.retain = False` covers every message sent
        from then on; this covers what was kept before.

        Default: no-op. A transport that keeps no last value has nothing to
        forget, and ignoring the call is correct, not lossy."""
        return None

    def declare_refresh_intervals(self, intervals: dict[str, float]) -> None:
        """Tell the transport which namespaces DECLARED a periodic cadence.

        The design is a declared
        refresh interval per namespace, and MQTT's retain path was built to
        consume one — `MQTTTransport(refresh_intervals=...)` existed from the
        day retain landed and was PERMANENTLY EMPTY, because nothing in the stack
        could declare a cadence yet. This is the call that fills it.

        WHY IT IS PUSHED BY THE BUS RATHER THAN PULLED BY THE TRANSPORT. A
        transport that reached into the bus for `Namespace` objects would know
        about the layer above it, and the CAN/UART/HTTP transports would each
        acquire that coupling to use a fact only MQTT can act on. A push keeps
        the transport knowing nothing but a dict of names to seconds.

        Default: no-op. A substrate with no expiry concept has nothing to do
        with this, and silently ignoring it is correct rather than lossy — the
        freshness contract is enforced RECEIVER-side by design, so a transport
        that cannot help is not a transport that breaks it.
        """
        return None

    # ----------------------------------------------------------------- #
    # FOREIGN CHANNELS — a PEER protocol carried by the same substrate.
    # ----------------------------------------------------------------- #
    # [SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-THESIS], extended 2026-08-11.
    #
    # THE PROBLEM THIS SOLVES, STATED PRECISELY. Three modules could not be
    # converted to the waist at all, and the reason was not laziness: they
    # relay `compose_projects/intelligence/<id>/{in,out}`, which is the composeio-channel MCP's
    # OWN wire (`channel.mjs`), NOT a ComposeBus namespace. It carries a bare
    # `{from, text}` payload on a bare topic — no envelope, no scope segment,
    # no `composeio/` prefix. `publish_state` cannot express it: it would
    # frame it as `composeio/global/intelligence/<id>/in` with a BusMessage
    # envelope, which is a different topic AND a different payload, i.e. a
    # wire change [CXC-SOB-CONTRACT-FROZEN] forbids.
    #
    # So the choice was: leave three modules on raw paho forever, or give the
    # waist a way to name a FOREIGN ADDRESS without naming a substrate. This
    # is the second. A foreign channel is an address in a peer protocol that
    # happens to be co-hosted on whatever substrate this transport speaks —
    # an MQTT topic here, a CAN arbitration-id range or a UART logical channel
    # elsewhere. The MODULE still never says "MQTT", never builds a client,
    # and never calls `loop_*`.
    #
    # WHY THIS IS A WAIST AND NOT A HOLE IN ONE. Three properties, each
    # load-bearing:
    #   1. It REFUSES a `composeio/` address (see `_reject_composeio_channel`).
    #      A module cannot use this to smuggle ordinary namespace traffic past
    #      `publish_state` — that is the abuse it would otherwise invite, and
    #      it fails loudly at the call, not in review.
    #   2. The DEFAULT is a LOUD refusal returning False, never a silent
    #      no-op. Today `channel_bridge` on a CAN-only device is DARK with no
    #      error — the exact defect [CXC-SOB-THESIS] exists to remove. After
    #      this, that same deployment logs "this transport cannot carry
    #      foreign channels" and the caller can see the refusal in its return
    #      value. Substrate-independence does not mean every substrate can do
    #      everything; it means the app learns when one cannot.
    #   3. It is a TRANSPORT capability, so adding CAN/UART carriage later is
    #      one override in one file, not an edit to every relay.
    FOREIGN_CHANNEL_FORBIDDEN_PREFIX = "composeio/"

    @staticmethod
    def _reject_composeio_channel(channel: str) -> None:
        """Refuse a foreign address that is really a ComposeBus topic.

        The one guard that keeps this seam from becoming the bypass it was
        added to retire. `publish_foreign("composeio/global/self/context", ...)`
        is a module hand-framing an envelope again, one layer down.
        """
        if str(channel).startswith(Transport.FOREIGN_CHANNEL_FORBIDDEN_PREFIX):
            raise ValueError(
                f"{channel!r} is a ComposeBus topic, not a foreign channel. "
                "The foreign-channel seam carries PEER protocols (the "
                "Intelligence channel's `compose_projects/intelligence/<id>/in`, a WLED device "
                "topic); ComposeBus traffic goes through "
                "`bus.publish_state(namespace, value)` so the transport owns "
                "the framing. Using this to hand-frame a `composeio/...` topic "
                "rebuilds the exact bypass [CXC-SOB-THESIS] removed.")

    def send_foreign(self, channel: str, payload, *, qos: int = 1) -> bool:
        """Carry *payload* to a FOREIGN *channel* on this substrate.

        Returns True iff the transport actually carried it. The default is a
        LOUD refusal — see the block comment above for why a silent no-op is
        the thing being fixed, not an acceptable fallback.
        """
        self._reject_composeio_channel(channel)
        import logging as _logging
        _logging.getLogger("composeio.transport").error(
            "%s cannot carry FOREIGN channel %r — this deployment's peer "
            "protocol traffic is NOT being delivered. Implement "
            "send_foreign() on this transport, or run the peer protocol over "
            "a substrate that has it ([CXC-SOB-THESIS]).",
            type(self).__name__, channel)
        return False

    def subscribe_foreign(self, channel: str, callback) -> bool:
        """Receive FOREIGN traffic on *channel*; `callback(channel, payload_bytes)`.

        The payload is delivered UNDECODED (bytes) — a foreign protocol owns
        its own encoding and the waist must not guess at it. Returns True iff
        the subscription was actually established.
        """
        self._reject_composeio_channel(channel)
        import logging as _logging
        _logging.getLogger("composeio.transport").error(
            "%s cannot subscribe FOREIGN channel %r — nothing will ever "
            "arrive on it, silently, which is the failure mode "
            "[CXC-SOB-THESIS] exists to remove.",
            type(self).__name__, channel)
        return False

    @abstractmethod
    def start(self):
        """Start the transport (connect, begin listening)."""

    @abstractmethod
    def stop(self):
        """Stop the transport (disconnect, cleanup)."""

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Check if transport is connected and operational.

        MUST be a PROPERTY, and must be CHEAP. Every caller reads it as an
        attribute — `bus.status()`, `app.py`, `link_health.py`,
        `project_validator`, `memory_monitor` — 12 sites, none with parens, plus
        `link_health` doing `bool(getattr(transport, "is_connected", False))`.

        If a transport needs to PROBE (do I/O) to answer, that belongs in a
        separate `check_connection()`; a property that performs I/O is a trap for
        every one of those attribute reads.
        """

    def __init_subclass__(cls, **kwargs):
        """Refuse, at CLASS-DEFINITION time, a plain-method `is_connected`.

        WHY THIS GUARD EXISTS (2026-08-08). `@property @abstractmethod` states
        the intent but does NOT enforce it: Python's ABC machinery only checks
        that the NAME is defined, so a subclass writing

            def is_connected(self) -> bool: ...

        satisfies `__abstractmethods__` and instantiates cleanly — then hands
        every caller a BOUND METHOD, which is always truthy. A dead link reports
        CONNECTED forever, silently. That is not hypothetical: `CANTransport` was
        written exactly that way hours before this guard, and only a conformance
        test caught it.

        A test only covers transports living in THIS repo. This covers any
        subclass anywhere, and turns a silent runtime lie into an import-time
        TypeError — the earliest possible moment.
        """
        super().__init_subclass__(**kwargs)
        attr = cls.__dict__.get("is_connected")
        if attr is not None and not isinstance(attr, property):
            raise TypeError(
                f"{cls.__name__}.is_connected must be a @property, not "
                f"{type(attr).__name__}. Every caller reads it as an attribute "
                "(bus.status(), link_health, app.py, ...), so a plain method "
                "hands them an always-truthy bound object and a DEAD link "
                "reports CONNECTED. If answering requires I/O, add a separate "
                "check_connection() method instead.")


class ActuationAllowMixin:
    """The operator's actuation table of a built-in transport
    ([REQ-TRANSPORT-ACTUATION-ALLOW], [REQ-ACTUATION-ALLOW-AT-ATTACH]).

    A sequence of namespace patterns in the bus's pattern grammar (an exact
    name, `p/*` or `*`), empty by default: the transport operator's consent for
    the actuators of the bus the transport is attached to. Never read from the
    transport's subscriptions, its filters or anything a far peer sends.
    Mixed in before `Transport` so its `allows` and `on_attach` win.
    """

    _actuation_allow: tuple = ()

    def __init__(self, *, actuation_allow=(), **kwargs) -> None:
        """Takes the table as the keyword `actuation_allow` (empty by default)
        and hands every other keyword on to the next base, so a transport can
        carry the base keywords (`transport_id`, `actuation_allow`) through its
        own `**kwargs` and declare only its own parameters. `transport_id` is
        checked first, then the table."""
        super().__init__(**kwargs)
        self._init_actuation_allow(actuation_allow)

    @staticmethod
    def _normalise_actuation_allow(patterns) -> tuple:
        if patterns is None:
            return ()
        if isinstance(patterns, str):
            raise TypeError(
                "actuation_allow takes a sequence of namespace patterns, not a "
                f"single string ({patterns!r})")
        out = []
        for p in patterns:
            if not isinstance(p, str) or not p:
                raise ValueError(
                    f"actuation_allow pattern must be a non-empty str, got {p!r}")
            if "*" in p and not _is_wildcard(p):
                raise ValueError(
                    f"actuation_allow pattern {p!r}: only an exact name, "
                    f"'prefix/*' or '*' is defined ([CXC-FL-PATTERN])")
            out.append(p)
        return tuple(out)

    def _init_actuation_allow(self, patterns) -> None:
        self._actuation_allow = self._normalise_actuation_allow(patterns)

    @property
    def actuation_allow(self) -> tuple:
        """The table, read-only."""
        return self._actuation_allow

    def set_actuation_allow(self, patterns) -> None:
        """Replace the whole table in one step (the operator API). Takes effect
        at the next call of `allows`."""
        self._actuation_allow = self._normalise_actuation_allow(patterns)

    def allows(self, name: str, peer_id: str | None = None) -> bool:
        """True exactly when a pattern of the table current at the call
        matches `name`. `peer_id` is ignored: one link."""
        return any(pattern_matches(p, name) for p in self._actuation_allow)

    def on_attach(self, bus) -> None:
        """Read the bus's attachment snapshot once and warn for each WILDCARD
        pattern of the table that matches a protected name in it. Reads the
        snapshot and the table, and changes nothing."""
        snapshot = bus.attachments()
        tid = self.transport_id
        for pattern in self._actuation_allow:
            if not _is_wildcard(pattern):
                continue
            for name in sorted(snapshot.protected):
                if pattern_matches(pattern, name):
                    _log.warning(
                        "transport %r: actuation_allow wildcard %r covers the "
                        "protected name %r on bus %r; every name under it is "
                        "consented for actuation through this transport",
                        tid, pattern, name, getattr(bus, "bus_id", "?"))
