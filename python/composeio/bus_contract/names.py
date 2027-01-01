"""Client ids, names, patterns, topics and broker addresses (spec 109: REQ-BCC-CLIENT-ID,
REQ-BCC-CLIENT-ID-DERIVATION, REQ-BCC-NAME-LIMIT, REQ-BCC-SUBSCRIBE-EXACT, REQ-BCC-SUBSCRIBE-PATTERN,
REQ-BCC-BROKER-PORT-DEFAULT). Topics are spec 01 section 6.2.1: `composeio/<scope>/<name>`."""
from __future__ import annotations

import re

from .constants import LIMITS, VERDICT_SUFFIXES

_ID = re.compile(r"[A-Za-z0-9._-]+\Z")
PREFIX_MAX = 24
TOPIC_ROOT = "composeio"


def client_id_problem(candidate) -> str | None:
    """None when `candidate` is a client id of the grammar; else what is wrong with it."""
    if not isinstance(candidate, str) or not candidate:
        return "a client id is 1 or more bytes"
    if len(candidate.encode("utf-8", "replace")) > LIMITS["L-CLIENT-ID-MAX"]:
        return f"a client id is at most {LIMITS['L-CLIENT-ID-MAX']} bytes"
    if not _ID.match(candidate):
        return "a client id holds only ASCII letters, digits, '-', '_' and '.'"
    return None


def check_client_id(candidate) -> str:
    problem = client_id_problem(candidate)
    if problem:
        raise ValueError(f"client id {candidate!r} refused: {problem}")
    return candidate


def derive_client_id(prefix: str, hardware_address) -> str:
    """`<prefix>-` and six lower-case hex digits from the last three bytes of the address.

    `hardware_address` is a text of hex bytes separated by `:` or `-`, or an integer."""
    problem = client_id_problem(prefix)
    if problem or len(prefix) > PREFIX_MAX:
        raise ValueError(f"prefix {prefix!r} refused: {problem or f'at most {PREFIX_MAX} bytes'}")
    if isinstance(hardware_address, int):
        tail = hardware_address & 0xFFFFFF
    else:
        parts = re.split(r"[:-]", str(hardware_address).strip())
        if len(parts) < 3 or not all(re.fullmatch(r"[0-9A-Fa-f]{1,2}", p) for p in parts):
            raise ValueError(f"hardware address {hardware_address!r} is not hex bytes")
        tail = int("".join(p.zfill(2) for p in parts[-3:]), 16)
    return check_client_id(f"{prefix}-{tail:06x}")


def name_problem(name) -> str | None:
    """None when `name` may be published or subscribed exactly; else why it is refused whole."""
    if not isinstance(name, str) or not name:
        return "an empty name"
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        return "a name that is not well-formed UTF-8"
    if size > LIMITS["L-NAME-MAX"]:
        return f"a name of {size} bytes, over {LIMITS['L-NAME-MAX']}"
    if any(c in name for c in "+#*"):
        return "a name holding '+', '#' or '*'"
    return None


def pattern_prefix(pattern) -> str | None:
    """'' for `*`, the prefix with its `/` for `<prefix>/*`, None for anything else."""
    if pattern == "*":
        return ""
    if isinstance(pattern, str) and pattern.endswith("/*") and len(pattern) > 2:
        prefix = pattern[:-1]
        return prefix if name_problem(prefix[:-1]) is None else None
    return None


def is_verdict_name(name: str) -> bool:
    return isinstance(name, str) and name.endswith(VERDICT_SUFFIXES)


def topic(scope: str, name: str) -> str:
    return f"{TOPIC_ROOT}/{scope}/{name}"


def exact_filter(name: str) -> str:
    return f"{TOPIC_ROOT}/+/{name}"


def pattern_filter(prefix: str) -> str:
    return f"{TOPIC_ROOT}/+/{prefix}#"


def split_topic(text: str):
    """-> (scope, name) of a topic of spec 01 section 6.2.1, or (None, None)."""
    parts = text.split("/", 2) if isinstance(text, str) else []
    if len(parts) != 3 or parts[0] != TOPIC_ROOT or not parts[2]:
        return None, None
    return parts[1], parts[2]


def parse_broker(address: str):
    """-> (host, port); a missing port is L-DEFAULT-PORT. `[v6]:port` and `mqtt://` are read too."""
    text = str(address).strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.rstrip("/")
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif text.count(":") == 1:
        host, port = text.split(":")
    else:
        host, port = text, ""
    if not host:
        raise ValueError(f"broker address {address!r} names no host")
    return host, int(port) if port else LIMITS["L-DEFAULT-PORT"]
