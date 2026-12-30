"""The envelope: what a client writes (REQ-BCC-ENVELOPE-KEYS, REQ-BCC-VALUE-FORMS,
REQ-BCC-NON-FINITE-NUMBER, REQ-BCC-SEQ, REQ-BCC-TS, REQ-BCC-RETAINED-EXPIRY) and how a received one
is read (IF-BCC-ENVELOPE-READER, REQ-BCC-ENVELOPE-READ). The bytes are spec 01 section 1.4."""
from __future__ import annotations

import json
import math

from .constants import DELIVERED_TYPES, LIMITS, OWNED_TYPES
from .names import split_topic

#: The lowest `ts` that is epoch seconds and not seconds since boot (REQ-BCC-TS).
EPOCH_FLOOR = 1_000_000_000
SEQ_WRAP = 2 ** 32


class Frame(bytes):
    """The serialised envelope, exactly the bytes sent, with what a transport needs beside them."""

    ns: str
    scope: str
    exp: int | None

    def __new__(cls, payload: bytes, *, ns: str, scope: str, exp=None):
        frame = super().__new__(cls, payload)
        frame.ns, frame.scope, frame.exp = ns, scope, exp
        return frame


class Delivered:
    """IF-BCC-DELIVERED-MESSAGE: what a subscriber is handed."""

    __slots__ = ("ns", "type", "val", "evt", "data", "src", "ts", "scope", "seq", "retained",
                 "age_s", "arrived_via", "exp")

    def __init__(self, ns, type_, **fields):
        self.ns, self.type = ns, type_
        for key in self.__slots__[2:]:
            setattr(self, key, fields.get(key))
        self.src = fields.get("src") or ""
        self.retained = bool(fields.get("retained"))

    def __repr__(self):
        return f"Delivered({self.ns!r}, {self.type!r}, val={self.val!r}, src={self.src!r})"

    def stored_copy(self, age_s):
        """This message as a late subscriber is handed it: a stored copy, marked retained."""
        fields = {key: getattr(self, key) for key in self.__slots__[2:]}
        fields.update(retained=True, age_s=age_s)
        return Delivered(self.ns, self.type, **fields)


# -- what a client writes ------------------------------------------------------------------------
def form_problem(value, depth=0) -> tuple | None:
    """-> None, or (counter, reason) for a value that is not one JSON value nested at most 8 deep.
    A text must be well-formed UTF-8 (a lone surrogate is not): it is refused, never raised."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        return None if is_utf8(value) else ("send_refused_type", "a text that is not well-formed UTF-8")
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return "send_refused_nonfinite", f"the non-finite number {value!r}"
        return None
    if isinstance(value, (list, tuple, dict)):
        if depth + 1 > LIMITS["L-JSON-DEPTH"]:
            return "send_refused_type", f"a value nested over {LIMITS['L-JSON-DEPTH']} deep"
        return _members_problem(value, depth + 1)
    return "send_refused_type", f"a value of type {type(value).__name__}"


def _members_problem(value, depth):
    if isinstance(value, dict):
        if not all(isinstance(k, str) and is_utf8(k) for k in value):
            return "send_refused_type", "an object with a key that is not a well-formed text"
        value = value.values()
    for member in value:
        problem = form_problem(member, depth)
        if problem:
            return problem
    return None


def is_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def event_problem(tag, data) -> tuple | None:
    if not isinstance(tag, str) or not is_utf8(tag) or \
            not 1 <= len(tag.encode("utf-8")) <= LIMITS["L-EVT-TAG-MAX"]:
        return "send_refused_type", f"an event tag of 1 to {LIMITS['L-EVT-TAG-MAX']} bytes is required"
    if not isinstance(data, dict):
        return "send_refused_type", "event data that is not an object"
    return form_problem(data)


def expiry_for(interval) -> int:
    """REQ-BCC-RETAINED-EXPIRY: the larger of 3 x the interval and the interval + 0.1 s, rounded up."""
    if interval is None:
        return LIMITS["L-RETAINED-EXPIRY-DEFAULT"]
    return math.ceil(round(staleness_timeout(interval), 9))


def staleness_timeout(interval) -> float:
    return max(LIMITS["L-LIVENESS-MULT"] * interval, interval + LIMITS["L-STALENESS-FLOOR"])


def epoch_ts(wall):
    """`ts` for a wall clock reading, or None when the clock is not known (REQ-BCC-TS)."""
    if wall is None or wall < EPOCH_FLOOR:
        return None
    ts = round(wall, 3)
    return int(ts) if ts == int(ts) else ts


def serialise(envelope: dict, *, exp=None) -> Frame:
    payload = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return Frame(payload.encode("utf-8"), ns=envelope["ns"], scope=envelope["scope"], exp=exp)


# -- how a received envelope is read -------------------------------------------------------------
class Unreadable(Exception):
    """A received message the reader drops; `counter` names the counter it moves."""

    def __init__(self, counter, reason):
        super().__init__(reason)
        self.counter = counter


def parse(payload: bytes):
    """The JSON value of a payload, or Unreadable (recv_dropped_malformed) for a text the client
    refuses: not UTF-8, not JSON, nested past what the parser holds, a NaN or Infinity token, a
    number too large to be finite, or a bad escape (a lone surrogate)."""
    try:
        body = json.loads(bytes(payload).decode("utf-8"))
        # Written back as the bus writes: a NaN or Infinity token (or a number too large to be
        # finite) and a lone surrogate escape are refused here, whatever json.loads accepted.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise Unreadable("recv_dropped_malformed",
                         f"an unreadable payload ({type(exc).__name__}: {str(exc)[:80]})") from None
    return body


def read(topic: str, payload: bytes) -> dict:
    """IF-BCC-ENVELOPE-READER over one payload: top-level keys only, the last of a twice-given key."""
    body = parse(payload)
    if not isinstance(body, dict):
        raise Unreadable("recv_dropped_malformed", "a payload that is not an object")
    topic_scope, topic_name = split_topic(topic)
    fields = {"ns": _ns(body, topic_name), "type": _type(body), "src": _text(body.get("src")),
              "scope": _scope(body, topic_scope), "seq": _integer(body.get("seq")),
              "ts": _number(body.get("ts")), "exp": _integer(body.get("exp"))}
    _value_fields(body, fields)
    return fields


def _ns(body, topic_name):
    ns = body.get("ns", topic_name)
    if not isinstance(ns, str) or not ns or len(ns.encode("utf-8")) > LIMITS["L-NAME-MAX"]:
        raise Unreadable("recv_dropped_malformed", "a name that is not a text of 1 to 95 bytes")
    return ns


def _type(body):
    kind = body.get("type", "state")
    if not isinstance(kind, str) or kind not in DELIVERED_TYPES + OWNED_TYPES:
        raise Unreadable("recv_dropped_unknown_type", f"the unknown type {kind!r}")
    return kind


def _value_fields(body, fields):
    if fields["type"] == "event":
        tag, data = body.get("evt"), body.get("data", {})
        if not isinstance(tag, str) or not 1 <= len(tag.encode("utf-8")) <= LIMITS["L-EVT-TAG-MAX"]:
            raise Unreadable("recv_dropped_malformed", "an event without a tag of 1 to 23 bytes")
        if not isinstance(data, dict):
            raise Unreadable("recv_dropped_malformed", "event data that is not an object")
        fields.update(evt=tag, data=data)
    elif "val" in body:
        fields["val"] = body["val"]
    elif fields["type"] == "state":
        raise Unreadable("recv_dropped_no_val", "a state without val")


def _scope(body, topic_scope):
    for scope in (body.get("scope"), topic_scope):
        if scope in ("local", "global", "remote"):
            return scope
    return "auto"


def _text(value):
    return value if isinstance(value, str) else ""


def _integer(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def seq_after(seq: int, last) -> bool:
    """True when `seq` follows `last` in the 32-bit order of spec 01 section 1.1 (wrap allowed)."""
    if last is None:
        return True
    return 0 < (seq - last) % SEQ_WRAP < SEQ_WRAP // 2
