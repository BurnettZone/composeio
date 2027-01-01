"""The v0.1 manifest validator ([CXC-PC-MANIFEST-FIELDS] and its neighbours).

This validator is AUTHORITATIVE. The JSON Schema shipped beside it
(``schema/manifest-0.1.schema.json``, see :func:`schema`) expresses every rule
a JSON Schema CAN express; the rules below need data the schema cannot see and
are enforced HERE ONLY:

  * the own-namespace rule: a ``bus`` namespace sits under
    ``plugins/<domain>/`` for THIS manifest's ``domain`` ([CXC-PC-BUS-BLOCK]);
  * the installing host's own key in ``hosts`` (``not supported on host
    <name>``) and that host's validation of its own section
    ([CXC-PC-HOST-SECTIONS]);
  * ``standard_questions`` naming a directory that exists inside the package
    ([CXC-PC-STANDARD-QUESTIONS]);
  * which refusal TEXT a refused key gets (reserved vs unknown);
  * the bus ``type`` list being computed from the installed composebus's
    ``MessageType`` ([CXC-PC-RULE-REAL-TYPES]);
  * three ``permissions`` rules ([CXC-PC-PERMISSIONS], r21): a bracketed
    IPv6 ``target`` in RFC 5952 canonical form, a ``path`` of at most 4096
    UTF-8 BYTES, and no duplicate entry.

``permissions`` is DECLARATION-ONLY ([CXC-PC-PERMISSIONS] never-verified):
this module checks that a declaration is well formed, and nothing anywhere in
the library checks, sandboxes or tests whether a plug-in's behaviour matches
it. The only readers of ``permissions`` are this validator, the consent
renderer and the grant builder (:mod:`compose_plugins.consent`).

Order: the ``contract`` version is checked FIRST and alone. A manifest the host
cannot read is never half-read ([CXC-PC-VERSION-RULE] which-side-breaks-first),
so a newer-MINOR manifest gets ONE refusal, naming both versions, and is not
also refused for keys a newer contract may define. Every other check then runs
and ALL refusals are reported together, each naming its field.

The validator reads JSON data only. It imports and runs nothing from the
plug-in ([CXC-PC-MANIFEST-FILE] rule).
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Callable, Iterable

from composebus.bus import validate_pattern
from composebus.transport import MessageType

from .errors import ContractVersionRefused, HostNameRefused, ManifestRefused, Refusal
from .requests import VERB
from .package import eula_path_problem, read_eula
from .version import HOST_CONTRACT, check_contract, parse_contract

# --------------------------------------------------------------------------- #
# The field set ([CXC-PC-MANIFEST-FIELDS]).
# --------------------------------------------------------------------------- #
REQUIRED_FIELDS = ("contract", "domain", "name", "version", "description",
                   "documentation", "requirements", "run", "hosts")
OPTIONAL_FIELDS = ("issue_tracker", "codeowners", "isolation_floor", "bus",
                   "standard_questions", "permissions", "license", "eula",
                   "capabilities", "warnings", "may_not_embed", "ui", "notices",
                   "tab", "verbs")
#: [CXC-PC-V02-VERSION-0-2] rule (3): fields defined from contract 0.2. A
#: manifest is read by the contract it STATES, so one that states an earlier
#: contract and carries any of these is refused naming the key.
FIELDS_FROM_0_2 = ("license", "eula")
#: [CXC-PC-V03-VERSION-0-3] rule (3): fields defined from contract 0.3, read by
#: the contract the manifest STATES, exactly as the 0.2 fields above
FIELDS_FROM_0_3 = ("capabilities", "warnings")
#: [CXC-PC-V04-MAY-NOT-EMBED] rule (3): the one field defined from contract 0.4,
#: read by the contract the manifest STATES, like the 0.2 and 0.3 fields above
FIELDS_FROM_0_4 = ("may_not_embed",)
#: [CXC-PC-V05-UI] rule (3): the one field defined from contract 0.5, read by the
#: contract the manifest STATES, like the fields above
FIELDS_FROM_0_5 = ("ui",)
#: the fields defined from contract 0.6, read by the contract the manifest STATES, like
#: the fields above: the notices a plug-in sends and reads, and its tab in the host
FIELDS_FROM_0_6 = ("notices", "tab")
#: (0.7) the one field defined from contract 0.7, read by the contract the manifest STATES: the
#: verbs of request and reply that the plug-in answers, asks and watches ([SPEC:REQREP-REQUEST-REPLY],
#: CFG-REQREP-VERB-MANIFEST)
FIELDS_FROM_0_7 = ("verbs",)
VERBS_KEYS = ("answers", "asks", "watches")
VERBS_MAX = 16
#: the one key inside ``ui`` defined from contract 0.6: why the page shall be reachable
#: from the home network
UI_HOME_KEY = "home_network"
HOME_REASON_MAX = 120
TAB_KEYS = ("after", "badge")
NOTICES_KEYS = ("publishes", "subscribes")
NOTICES_MAX = 16
#: [CXC-PC-V05-UI] rule (5): the only keys inside ``ui``, required first
UI_REQUIRED_KEYS = ("port_arg", "ui_path")
UI_KEYS = ("port_arg", "ui_path", "health_path")
#: [CXC-PC-V05-UI] rule (6): the literal placeholder a ``port_arg`` must contain
UI_PORT_PLACEHOLDER = "{port}"
#: [CXC-PC-V03-CAPABILITIES] rule (2) and [CXC-PC-V03-WARNINGS] rules (2) to (5)
CAPABILITIES_MAX = 16
WARNINGS_MAX = 8
WARNING_KEYS = ("id", "title", "text")
WARNING_TITLE_MAX = 120
WARNING_TEXT_MAX = 2000
#: the one capability token defined in 0.3 ([CXC-PC-V03-CAPABILITIES] rule (3))
CAPABILITY_AGENT_MESSAGING = "agent-messaging"
#: [CXC-PC-V02-LICENSE-FIELD] length: 1 to 256 ASCII characters
LICENSE_MAX_CHARS = 256
GENERATED_FIELDS = ("config_schema",)
CORE_FIELDS = REQUIRED_FIELDS + OPTIONAL_FIELDS + GENERATED_FIELDS

RUN_FIELDS = ("form", "entry")
BUS_FIELDS = ("publishes", "subscribes")
BUS_ENTRY_FIELDS = ("namespace", "type")

ISOLATION_LEVELS = ("inprocess", "subprocess")

# --------------------------------------------------------------------------- #
# Declared permissions ([CXC-PC-PERMISSIONS], r21): declaration-only.
# --------------------------------------------------------------------------- #
PERMISSIONS_FIELDS = ("network", "filesystem")
NETWORK_ENTRY_FIELDS = ("direction", "target", "purpose")
FILESYSTEM_ENTRY_FIELDS = ("path", "access", "purpose")
NETWORK_DIRECTIONS = ("outbound", "inbound")
FILESYSTEM_ACCESS = ("read", "read-write")
PURPOSE_MAX_CODE_POINTS = 200
PATH_MAX_UTF8_BYTES = 4096

# --------------------------------------------------------------------------- #
# Reserved names ([CXC-PC-RESERVED-NAMES]); each is refused like an unknown key.
# --------------------------------------------------------------------------- #
HA_RESERVED_KEYS = (
    "dependencies", "after_dependencies", "iot_class", "integration_type",
    "categories", "quality_scale", "loggers", "import_executor",
    "preview_features", "disabled", "arch", "stage", "url", "image", "ports",
    "watchdog", "map", "devices", "privileged",
)
HA_OTHER_NAMES_RESERVED = (
    "config_flow", "single_config_entry", "mqtt", "zeroconf", "ssdp", "homekit",
    "bluetooth", "dhcp", "usb", "lorawan", "supported_by", "iot_standards",
)
#: other-reserved items that are KEYS at the top level
OTHER_RESERVED_KEYS = ("upgrade",)
#: other-reserved items that are KEYS inside ``bus`` (the selector-scoped form)
BUS_RESERVED_KEYS = ("read", "publish")
#: other-reserved VALUES of ``run.form``
RUN_FORMS_RESERVED = ("process", "container")
RUN_FORM = "python"

# --------------------------------------------------------------------------- #
# Bus types ([CXC-PC-RULE-REAL-TYPES], [CXC-PC-BUS-BLOCK] type-vocabulary).
# --------------------------------------------------------------------------- #
BUS_TYPES_ALLOWED = ("STATE", "EVENT")
#: the eight composebus-v0.1.0 MessageType members reserved to kernel/host traffic
BUS_TYPES_RESERVED = ("CONFIG_PUSH", "CONFIG_REQUEST", "HEARTBEAT", "DISCOVERY",
                      "TIME_SYNC", "BINDING", "ACK", "LOG_ENTRY")


def message_type_names() -> "tuple[str, ...]":
    """The member names of the INSTALLED composebus ``MessageType``."""
    return tuple(m.name for m in MessageType)


def check_bus_type_vocabulary() -> None:
    """Fail unless the installed ``MessageType`` is exactly STATE, EVENT and the
    eight reserved names ([CXC-PC-RULE-REAL-TYPES] verify-machine: a renamed
    member fails the check)."""
    installed = set(message_type_names())
    expected = set(BUS_TYPES_ALLOWED) | set(BUS_TYPES_RESERVED)
    if installed != expected:
        raise RuntimeError(
            "composebus MessageType does not match contract 0.1's bus type "
            f"vocabulary: missing from composebus {sorted(expected - installed)}, "
            f"not known to the contract {sorted(installed - expected)}")


# --------------------------------------------------------------------------- #
# Value rules.
# --------------------------------------------------------------------------- #
# ONE dialect-neutral pattern per string rule, DEFINED ONCE: the validator
# searches with these exact strings (``re.search``) and the shipped JSON Schema
# is BUILT from them (:func:`build_schema`), so the two cannot drift
# ([CXC-PC-MANIFEST-FIELDS] qa-wave1-rulings S1). They are written in the
# subset where ECMA-262 (with the ``u`` flag, as Draft 2020-12 validators use)
# and Python ``re`` agree: ``^`` + ``(?![\s\S])`` instead of ``$`` (Python's
# ``$`` also matches before a trailing newline), ``[0-9]`` instead of ``\d``
# (Unicode digits in Python), explicit classes instead of ``\s``/``\S``/``\w``
# (their sets differ between dialects), and ``[\s\S]`` instead of ``.``.
_END = r"(?![\s\S])"


def _cls(ranges: "tuple[tuple[int, int], ...]") -> str:
    r"""The inside of a character class for code point ranges. BMP points are
    written ``\uXXXX``; astral points as literal characters (``\u{...}`` is
    ECMA-only and ``\U...`` Python-only)."""
    def one(c: int) -> str:
        return f"\\u{c:04x}" if c <= 0xFFFF else chr(c)
    return "".join(one(a) if a == b else f"{one(a)}-{one(b)}" for a, b in ranges)


#: Python ``str.isspace()`` code points (frozen; Unicode 15.1)
WHITESPACE_RANGES = ((0x9, 0xd), (0x1c, 0x20), (0x85, 0x85), (0xa0, 0xa0),
                     (0x1680, 0x1680), (0x2000, 0x200a), (0x2028, 0x2029),
                     (0x202f, 0x202f), (0x205f, 0x205f), (0x3000, 0x3000))
#: Unicode general category Cf (format) code points (frozen; Unicode 15.1)
FORMAT_RANGES = ((0xad, 0xad), (0x600, 0x605), (0x61c, 0x61c), (0x6dd, 0x6dd),
                 (0x70f, 0x70f), (0x890, 0x891), (0x8e2, 0x8e2), (0x180e, 0x180e),
                 (0x200b, 0x200f), (0x202a, 0x202e), (0x2060, 0x2064), (0x2066, 0x206f),
                 (0xfeff, 0xfeff), (0xfff9, 0xfffb), (0x110bd, 0x110bd), (0x110cd, 0x110cd),
                 (0x13430, 0x1343f), (0x1bca0, 0x1bca3), (0x1d173, 0x1d17a),
                 (0xe0001, 0xe0001), (0xe0020, 0xe007f))
#: every line and paragraph separator (``str.splitlines`` boundaries)
LINE_BREAK_RANGES = ((0xa, 0xd), (0x1c, 0x1e), (0x85, 0x85), (0x2028, 0x2029))
UNICODE_VERSION_FROZEN = "15.1.0"

_WS = _cls(WHITESPACE_RANGES)
_BLANK = _WS + _cls(FORMAT_RANGES)          # "empty" = only whitespace and Cf
_LB = _cls(LINE_BREAK_RANGES)
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_SEMVER = (r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
           r"(?:-(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)"
           r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*)?"
           r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?")
_PIN_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
# permissions.network[].target ([CXC-PC-PERMISSIONS] network-entry). A host name
# is lowercase LDH labels of 1 to 63, no '-' at either end, single '.', at most
# 253 characters (the lookahead), no trailing '.', and (architect ruling for
# r22, RFC 3696 section 2) a FINAL label that is not all-numeric: so a target of
# digits and dots is accepted only as a canonical dotted-quad IPv4 (010.0.0.1,
# 256.1.1.1 and printer.123 are refused). The bracketed IPv6 form is
# matched LOOSELY here (lowercase hex and ':'); RFC 5952 canonicality needs a
# parse, so the validator alone checks it (SCHEMA_INEXPRESSIBLE).
_LDH_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = (rf"(?=[a-z0-9.-]{{1,253}}(?::|{_END}))(?:{_LDH_LABEL}\.)*"
             rf"(?=[0-9]*[a-z-]){_LDH_LABEL}")
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])"
_IPV4 = rf"{_OCTET}(?:\.{_OCTET}){{3}}"
_IPV6_BRACKETED_LOOSE = r"\[[0-9a-f:]{2,39}\]"
_PORT = (r"(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}"
         r"|655[0-2][0-9]|6553[0-5])")
#: Unicode general category Cc (control): C0, DEL and C1
CONTROL_RANGES = ((0x0, 0x1f), (0x7f, 0x9f))
_CC = _cls(CONTROL_RANGES)
#: Cc without line feed: what a warning's ``text`` may not hold ([CXC-PC-V03-WARNINGS] (5))
_CC_NO_LF = _cls(((0x0, 0x9), (0xb, 0x1f), (0x7f, 0x9f)))
_FS_SEGMENT = rf"(?!\.\.?(?:/|{_END}))[^/~*?\[{_CC}]+"
_EULA_SEG = rf"(?!\.\.?(?:/|{_END}))[^/\\{_CC}]+"
_PIN_VERSION = r"[A-Za-z0-9][A-Za-z0-9.+!_-]*"
#: the two parts of a notice's name, ``notice/<audience>/<kind>``
_AUDIENCE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_KIND = r"[a-z][a-z0-9_-]{0,31}"
# PEP 503 spellings of the host-provided names (case-insensitive by hand)
_HOST_PROVIDED_LOOKAHEAD = (
    r"(?!(?:[Cc][Oo][Mm][Pp][Oo][Ss][Ee][Bb][Uu][Ss]"
    r"|[Cc][Oo][Mm][Pp][Oo][Ss][Ee][-_.]+[Pp][Ll][Uu][Gg][Ii][Nn][Ss]"
    r"|[Cc][Oo][Mm][Pp][Oo][Ss][Ee][Ii][Oo])==)")

PATTERNS = {
    "domain": rf"^[a-z][a-z0-9_]*{_END}",
    # host-name-rule (r10): never the built-in grant prefixes bus / code
    "host_name": rf"^(?!(?:bus|code|permission){_END})[a-z][a-z0-9_]*{_END}",
    "name": rf"[^{_BLANK}]",
    "version": rf"^{_SEMVER}{_END}",
    "description": rf"^[^{_LB}]*[^{_BLANK}][^{_LB}]*{_END}",
    "documentation": rf"^https://[^{_WS}/?#]+[^{_WS}]*{_END}",
    "issue_tracker": rf"^[Hh][Tt][Tt][Pp][Ss]?://[^{_WS}/?#]+[^{_WS}]*{_END}",
    "codeowner": rf"^@[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?{_END}",
    "pin": rf"^{_PIN_NAME}=={_PIN_VERSION}{_END}",
    "requirement": rf"^{_HOST_PROVIDED_LOOKAHEAD}{_PIN_NAME}=={_PIN_VERSION}{_END}",
    "entry": rf"^{_IDENT}(?:\.{_IDENT})*:{_IDENT}(?:\.{_IDENT})*{_END}",
    # exact topics: single-/ separated segments of [A-Za-z0-9_-]+, no wildcards
    # (qa-wave1-rulings G3); the domain segment is checked by the validator
    "namespace": rf"^plugins/[a-z][a-z0-9_]*(?:/[A-Za-z0-9_-]+)+{_END}",
    # [CXC-PC-PERMISSIONS] (r21): `any` stands alone; otherwise a host name,
    # an IPv4 address or a bracketed IPv6 address, then an optional port
    "permission_target": (rf"^(?:any|(?!any:)(?:{_HOSTNAME}|{_IPV4}|{_IPV6_BRACKETED_LOOSE})"
                          rf"(?::{_PORT})?){_END}"),
    # an absolute POSIX path; no empty, '.' or '..' segment; no trailing '/'
    # except '/' itself; no '~', '*', '?', '[' or control character
    "permission_path": rf"^/(?:{_FS_SEGMENT}(?:/{_FS_SEGMENT})*)?{_END}",
    # non-empty and one line, exactly as `description` (readings (12), N3)
    "permission_purpose": rf"^[^{_LB}]*[^{_BLANK}][^{_LB}]*{_END}",
    # [CXC-PC-V02-EULA-FIELD] path-rule: single-'/' separated segments, none
    # empty, '.' or '..'; no leading '/', drive prefix, backslash, control
    # character or trailing '/' (the 255-byte limit is the validator's alone)
    "eula": rf"^(?![A-Za-z]:)(?:{_EULA_SEG}/)*{_EULA_SEG}{_END}",
    # [CXC-PC-V03-CAPABILITIES] rule (2) and [CXC-PC-V03-WARNINGS] rule (3)
    "capability_token": rf"^[a-z][a-z0-9-]{{0,63}}{_END}",
    "warning_id": rf"^[a-z][a-z0-9_-]{{0,63}}{_END}",
    # one line and not blank, exactly as `description` (readings (12)); the
    # 120 code point bound is the schema's maxLength and the validator's
    "warning_title": rf"^[^{_LB}]*[^{_BLANK}][^{_LB}]*{_END}",
    # not blank, no control character other than line feed
    "warning_text": rf"^[^{_CC_NO_LF}]*[^{_BLANK}{_CC_NO_LF}][^{_CC_NO_LF}]*{_END}",
    "notice_kind": rf"^{_KIND}{_END}",
    # (0.7) a verb of request and reply: requests.VERB, one word or two joined by one dot
    "verb": rf"^{VERB}{_END}",
    # notice/*, notice/*/<kind>, notice/<audience>/* or notice/<audience>/<kind>
    "notice_entry": (rf"^notice/(?:\*|\*/{_KIND}|{_AUDIENCE}/\*|{_AUDIENCE}/{_KIND}){_END}"),
    "standard_questions": (r"^(?![/\\])(?![A-Za-z]:)"
                           r"(?!(?:[\s\S]*[/\\])?\.\.(?:[/\\]|(?![\s\S])))[\s\S]+" + _END),
}
NAMESPACE_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_PIN_PARTS_RE = re.compile(rf"(?P<name>{_PIN_NAME})==(?P<version>{_PIN_VERSION})")


def matches(rule: str, value: object) -> bool:
    """True iff ``value`` is a string the named pattern accepts (``re.search``,
    which is JSON Schema's ``pattern`` semantics)."""
    return isinstance(value, str) and re.search(PATTERNS[rule], value) is not None


def is_notice(name: object) -> bool:
    """True iff ``name`` is the whole name of a notice, ``notice/<audience>/<kind>``."""
    return matches("notice_entry", name) and "*" not in name  # type: ignore[operator]


def notice_covers(entry: str, other: str) -> bool:
    """True iff ``entry`` takes every notice that ``other`` (an entry or a name) takes."""
    def parts(text: str) -> "list[str]":       # ``notice/*`` reads as ``notice/*/*``
        return [*text.split("/"), "*"][1:3]
    return all(a in ("*", b) for a, b in zip(parts(entry), parts(other)))


_LINE_BREAK_RE = re.compile(f"[{_LB}]")


def has_line_break(value: str) -> bool:
    """N3 one-line rule: True iff ``value`` holds ANY character of the frozen
    line-break set (\\n, \\r, VT, FF, FS, GS, RS, U+0085, U+2028, U+2029)."""
    return _LINE_BREAK_RE.search(value) is not None


#: the code-grant body: a PEP 503 NORMALIZED name, "==", a pin version
CODE_GRANT_RE = re.compile(rf"code:[a-z0-9]+(?:-[a-z0-9]+)*=={_PIN_VERSION}", re.ASCII)
#: the bus-grant forms, namespace grammar as in PATTERNS["namespace"]
BUS_GRANT_RE = re.compile(
    r"bus\.(?:publish|subscribe):plugins/[a-z][a-z0-9_]*(?:/[A-Za-z0-9_-]+)+:(?:STATE|EVENT)",
    re.ASCII)


RESERVED_HOST_NAMES = ("bus", "code", "permission")


def check_host_name(name: object) -> str:
    """[CXC-PC-HOST-SECTIONS] host-name-rule (r10; ``permission`` refused
    since r21, with the ``permission.`` grant forms), applied to the HOST'S OWN
    name wherever the library takes one. Raises :class:`HostNameRefused`."""
    if not matches("host_name", name):
        raise HostNameRefused(name)
    return name  # type: ignore[return-value]


def is_blank(value: str) -> bool:
    """Reading (4) with N3: no character that is neither whitespace nor Cf."""
    return re.search(PATTERNS["name"], value) is None


#: packages the HOST provides; a manifest's requirements may not name them
HOST_PROVIDED_PACKAGES = ("composebus", "compose-plugins", "composeio")


_PEP503_SEP_RE = re.compile(r"[-_.]+")


def normalize_requirement_name(name: str) -> str:
    """FULL PEP 503 normalization: lowercase, every run of ``-``, ``_`` and
    ``.`` collapsed to one ``-`` ([CXC-PC-MANIFEST-FIELDS]
    host-provided-normalization, r6). This is how pip names a distribution,
    so ``compose.plugins`` IS ``compose-plugins``."""
    return _PEP503_SEP_RE.sub("-", name).lower()


def parse_pin(pin: str) -> "tuple[str, str]":
    """``name==version`` -> (PEP 503 name, version). The pin must already
    match ``PATTERNS['pin']``."""
    m = _PIN_PARTS_RE.fullmatch(pin)
    if m is None:
        raise ValueError(f"not an exact pin: {pin!r}")
    return normalize_requirement_name(m.group("name")), m.group("version")


def _sq_path_problem(value: str) -> "str | None":
    """Why a ``standard_questions`` path is refused by SHAPE, or None. Agrees
    with ``PATTERNS['standard_questions']`` (tested)."""
    if value == "":
        return "is empty"
    if value.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", value):
        return "is absolute (it must be a relative path inside the package)"
    if ".." in re.split(r"[/\\]", value):
        return "contains '..' (it must stay inside the package)"
    return None


# --------------------------------------------------------------------------- #
# `license` ([CXC-PC-V02-LICENSE-FIELD], contract 0.2): an SPDX license
# expression, SHAPE-checked only. No id is looked up in the SPDX License List
# (a copy goes stale and would refuse a valid new id); the field is
# informational: shown at consent, never verified, never part of a grant.
# --------------------------------------------------------------------------- #
_LICENSE_ID_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-")
#: an idstring equal to one of these is refused (NONE and NOASSERTION describe
#: an absent declaration, which is written by leaving the field out)
LICENSE_RESERVED_WORDS = ("AND", "OR", "WITH", "NONE", "NOASSERTION")


class _LicenseShape(Exception):
    pass


class _LicenseParser:
    """expression = term ((" AND " | " OR ") term)*; term = "(" expression ")"
    | simple [" WITH " idstring]; simple = idstring ["+"] | "LicenseRef-"
    idstring | "DocumentRef-" idstring ":LicenseRef-" idstring."""

    def __init__(self, text: str):
        self.t, self.i = text, 0

    def parse(self) -> None:
        self.expression()
        if self.i != len(self.t):
            raise _LicenseShape(f"unexpected text at character {self.i + 1}")

    def _eat(self, token: str) -> bool:
        if self.t.startswith(token, self.i):
            self.i += len(token)
            return True
        return False

    def expression(self) -> None:
        self.term()
        while self._eat(" AND ") or self._eat(" OR "):
            self.term()

    def term(self) -> None:
        if self._eat("("):
            self.expression()
            if not self._eat(")"):
                raise _LicenseShape("unbalanced parentheses (a '(' is not closed)")
            return
        self.simple()
        if self._eat(" WITH "):
            self.idstring("the exception id after WITH")

    def idstring(self, what: str) -> str:
        start = self.i
        while self.i < len(self.t) and self.t[self.i] in _LICENSE_ID_CHARS:
            self.i += 1
        word = self.t[start:self.i]
        if not word:
            raise _LicenseShape(f"{what} is missing at character {start + 1}")
        if word in LICENSE_RESERVED_WORDS:
            raise _LicenseShape(f"{word!r} is an operator or a reserved word, not an id")
        return word

    def simple(self) -> None:
        word = self.idstring("a license id")
        if word.startswith("DocumentRef-") and self._eat(":LicenseRef-"):
            self.idstring("the LicenseRef id after ':LicenseRef-'")
            return
        self._eat("+")


def license_problem(value: object) -> "str | None":
    """Why a ``license`` value is refused, or None ([CXC-PC-V02-LICENSE-FIELD])."""
    if not isinstance(value, str):
        return f"{value!r} must be a string (an SPDX license expression)"
    if value == "":
        return "'' is empty (leave the field out to declare no licence)"
    if len(value) > LICENSE_MAX_CHARS:
        return f"is {len(value)} characters; at most {LICENSE_MAX_CHARS} are allowed"
    if not value.isascii():
        return f"{value!r} is not ASCII"
    try:
        _LicenseParser(value).parse()
    except _LicenseShape as exc:
        return (f"{value!r} is not an SPDX license expression: {exc} (operators are "
                "AND, OR and WITH, upper-case, with one space on each side)")
    except RecursionError:
        return f"{value!r} nests parentheses too deeply"
    return None


def _describe_unknown_key(key: str, where: str) -> str:
    if where == "" and key in HA_RESERVED_KEYS:
        return ("reserved name (Home Assistant) — not in contract 0.1; "
                "a manifest carrying it is refused")
    if where == "" and key in HA_OTHER_NAMES_RESERVED:
        return ("reserved name (Home Assistant integration manifest) — not in "
                "contract 0.1; a manifest carrying it is refused")
    if where == "" and key in OTHER_RESERVED_KEYS:
        return ("reserved for v0.2 (the upgrade block) — not in contract 0.1; "
                "a manifest carrying it is refused")
    if where == "bus" and key in BUS_RESERVED_KEYS:
        return ("reserved for v0.2 (the selector-scoped bus permission form) — "
                "not in contract 0.1; refused")
    return "unknown key — contract 0.1 does not define it; refused"


# --------------------------------------------------------------------------- #
# The host-facing inputs.
# --------------------------------------------------------------------------- #
#: A host's validator for its OWN section: takes the section's JSON value and
#: returns the refusals for it, with ``field`` RELATIVE to the section ("" for
#: the section itself). The library prefixes ``hosts.<host>``.
SectionValidator = Callable[[Any], Iterable[Refusal]]


class _NoPackage:
    def __repr__(self) -> str:
        return "<no package>"


NO_PACKAGE: Any = _NoPackage()


@dataclass(frozen=True)
class Advisory:
    """One advisory of the validation result ([CXC-PC-V03-GRANT-FREE-CONFIG]
    rule (2)): ``code`` is ``config-grant-bearing``, ``field`` the pointer of
    the property (for example ``config_schema/properties/target_host``) and
    ``message`` says which test matched. An advisory never refuses."""

    code: str
    field: str
    message: str


@dataclass(frozen=True)
class Manifest:
    """A manifest that passed :func:`validate_manifest`. ``data`` is the parsed
    JSON, unchanged. (0.3) ``advisories`` is a read-only tuple of
    :class:`Advisory`, empty unless the manifest states contract 0.3 or later."""

    data: dict
    advisories: "tuple[Advisory, ...]" = field(default=(), compare=False, repr=False)

    @property
    def capabilities(self) -> "tuple[str, ...]":
        """The declared capability tokens, in declared order; () when none."""
        return tuple(self.data.get("capabilities", ()))

    @property
    def may_not_embed(self) -> bool:
        """(0.4) True iff the plug-in declares that its app must not be embedded
        in a host's own UI; False when the field is absent. Recorded and exposed,
        never verified ([CXC-PC-V04-MAY-NOT-EMBED])."""
        return self.data.get("may_not_embed", False) is True

    @property
    def ui(self) -> "dict | None":
        """(0.5) The declared ``ui`` object as authored (a list stays a list, a
        string stays a string; nothing tokenised, no defaults filled in), as a
        copy that cannot change the manifest; None when the field is absent.
        Recorded and exposed, never verified ([CXC-PC-V05-UI] rule (11))."""
        if "ui" not in self.data:
            return None
        return copy.deepcopy(self.data["ui"])

    @property
    def warnings(self) -> "tuple[dict, ...]":
        """The plug-in's declared warnings ``{id, title, text}``; () when none."""
        return tuple(self.data.get("warnings", ()))

    @property
    def domain(self) -> str:
        return self.data["domain"]

    @property
    def version(self) -> str:
        return self.data["version"]

    @property
    def contract(self) -> str:
        return self.data["contract"]

    @property
    def isolation_floor(self) -> str:
        return self.data.get("isolation_floor", "inprocess")

    @property
    def publishes(self) -> "list[tuple[str, str]]":
        return [(e["namespace"], e["type"])
                for e in self.data.get("bus", {}).get("publishes", [])]

    @property
    def subscribes(self) -> "list[tuple[str, str]]":
        return [(e["namespace"], e["type"])
                for e in self.data.get("bus", {}).get("subscribes", [])]

    @property
    def notice_publishes(self) -> "list[str]":
        """(0.6) The kinds of notices the plug-in may send; [] when none."""
        return list(self.data.get("notices", {}).get("publishes", []))

    @property
    def notice_subscribes(self) -> "list[str]":
        """(0.6) The entries of the notices the plug-in may read; [] when none."""
        return list(self.data.get("notices", {}).get("subscribes", []))

    def verbs(self, key: str) -> "list[str]":
        """(0.7) The verbs of ``verbs.<key>`` (``answers``, ``asks`` or ``watches``); [] when
        none."""
        return list((self.data.get("verbs") or {}).get(key, []))

    @property
    def page_grants(self) -> "list[tuple[str, str, str]]":
        """(0.6) What the page asks for, as (label, consent line, grant)."""
        out, tab = [], self.data.get("tab")
        if tab is not None:
            below = f' below "{tab["after"]}"' if "after" in tab else ""
            number = " with a number" if "badge" in tab else ""
            comma = "," if below and number else ""
            out.append(("page", f"shows a tab{below}{comma}{number}", "ui.tab"))
        if UI_HOME_KEY in (self.data.get("ui") or {}):
            out.append(("page", "can be opened from other devices in your home network: "
                        + self.data["ui"][UI_HOME_KEY], "ui.home_network"))
        return out

    @property
    def network_permissions(self) -> "list[tuple[str, str, str]]":
        """Declared (direction, target, purpose); [] when none declared."""
        return [(e["direction"], e["target"], e["purpose"])
                for e in self.data.get("permissions", {}).get("network", [])]

    @property
    def filesystem_permissions(self) -> "list[tuple[str, str, str]]":
        """Declared (access, path, purpose); [] when none declared."""
        return [(e["access"], e["path"], e["purpose"])
                for e in self.data.get("permissions", {}).get("filesystem", [])]

    def host_section(self, host: str) -> Any:
        return self.data["hosts"][host]


def validate_manifest(manifest: Any, *, host: str,
                      section_validator: SectionValidator,
                      package: Any,
                      host_contract: str = HOST_CONTRACT) -> Manifest:
    """Validate a parsed manifest for installation on ``host``.

    ``section_validator`` validates ``hosts.<host>``; it is REQUIRED (each host
    owns its own section's schema). ``package`` is the
    :class:`~compose_plugins.package.PackageSource` the manifest came from, used
    to check that ``standard_questions`` exists inside it. Pass
    ``NO_PACKAGE`` to validate without a package: a manifest that then carries
    ``standard_questions`` is REFUSED, because its existence cannot be checked
    (never passed unchecked).

    Raises :class:`ManifestRefused` naming every refused field.
    """
    check_host_name(host)
    if not callable(section_validator):
        raise TypeError("validate_manifest: section_validator is required "
                        "(each host validates its own section)")
    if not isinstance(manifest, dict):
        raise ManifestRefused([Refusal(
            "(manifest)", f"must be a JSON object, got {type(manifest).__name__}")])

    # 1. The contract version, FIRST and alone.
    _check_contract_alone(manifest, host_contract)

    out: list[Refusal] = []

    def refuse(field: str, message: str) -> None:
        out.append(Refusal(field, message))

    # 1b. [CXC-PC-V02-VERSION-0-2] rule (3): a manifest is read by the contract
    # it STATES, so a 0.2 key in a manifest that states an earlier contract is
    # refused naming the key (its value is then not checked).
    stated = manifest.get("contract")
    from_0_2 = _refuse_keys_of_a_later_contract(manifest, stated, 2, FIELDS_FROM_0_2, refuse)
    # (0.3) [CXC-PC-V03-VERSION-0-3] rule (3): the same reading for the 0.3 keys
    from_0_3 = _refuse_keys_of_a_later_contract(manifest, stated, 3, FIELDS_FROM_0_3, refuse)
    # (0.4) [CXC-PC-V04-MAY-NOT-EMBED] rule (3): the same reading for the 0.4 key
    from_0_4 = _refuse_keys_of_a_later_contract(manifest, stated, 4, FIELDS_FROM_0_4, refuse)
    # (0.5) [CXC-PC-V05-UI] rule (3): the same reading for the 0.5 key
    from_0_5 = _refuse_keys_of_a_later_contract(manifest, stated, 5, FIELDS_FROM_0_5, refuse)
    # (0.6) the same reading for the 0.6 key
    from_0_6 = _refuse_keys_of_a_later_contract(manifest, stated, 6, FIELDS_FROM_0_6, refuse)
    # (0.7) the same reading for the 0.7 key
    from_0_7 = _refuse_keys_of_a_later_contract(manifest, stated, 7, FIELDS_FROM_0_7, refuse)

    # 2. Unknown / reserved top-level keys, and 3. missing required fields.
    _check_key_set(manifest, refuse)

    # 4. Field values, in this order: the fields of contract 0.1, then the
    # fields each later contract added, then ``hosts``.
    domain_ok = _check_identity_fields(manifest, refuse)
    _check_describing_fields(manifest, refuse)
    _check_run_fields(manifest, refuse)
    _check_declared_blocks(manifest, domain_ok, package, refuse)
    _check_fields_from_0_2(manifest, from_0_2, package, out)
    _check_fields_from_0_3(manifest, from_0_3, refuse)
    _check_may_not_embed(manifest, from_0_4, refuse)
    ui_valid = _check_ui(manifest, from_0_5, out, refuse)
    _check_fields_from_0_6(manifest, from_0_6, refuse)
    if "verbs" in manifest and from_0_7:
        _validate_verbs(manifest["verbs"], refuse)
    _check_hosts(manifest, host, section_validator, ui_valid, refuse)

    if out:
        raise ManifestRefused(out)
    advisories = config_advisories(manifest.get("config_schema")) if from_0_3 else ()
    return Manifest(data=manifest, advisories=advisories)


def _check_contract_alone(manifest: dict, host_contract: str) -> None:
    """The contract version rule: a manifest this host cannot read is refused
    for its ``contract`` and for nothing else."""
    try:
        if "contract" in manifest:
            check_contract(manifest["contract"], host_contract)
        else:
            check_contract(host_contract=host_contract)
    except ContractVersionRefused as exc:
        raise ManifestRefused([Refusal("contract", str(exc).removeprefix("contract: "))]) from exc


def _refuse_keys_of_a_later_contract(manifest: dict, stated: Any, minor: int,
                                     keys: "tuple[str, ...]", refuse) -> bool:
    """True iff the contract the manifest STATES is 0.``minor`` or later, so that
    it defines ``keys``. When it does not, each of ``keys`` the manifest carries
    is refused naming the key."""
    defined = parse_contract(stated) >= (0, minor) if stated is not None else False
    for key in keys:
        if key in manifest and not defined:
            refuse(key, f"defined from contract 0.{minor}; this manifest states contract "
                        f"{stated!r}, which does not define it (a manifest is read by "
                        "the contract it states)")
    return defined


def _check_key_set(manifest: dict, refuse) -> None:
    """Which top-level keys the manifest holds, whatever their values."""
    # 2. Unknown / reserved top-level keys.
    for key in manifest:
        if key not in CORE_FIELDS:
            refuse(key, _describe_unknown_key(key, ""))

    # 3. Missing required fields.
    for key in REQUIRED_FIELDS:
        if key not in manifest:
            refuse(key, "required field missing")
    if "config_schema" not in manifest:
        refuse("config_schema", "missing — the manifest is not built "
               "(run `compose-plugin build`; config_schema is always present "
               "in a built manifest)")


def _check_identity_fields(manifest: dict, refuse) -> bool:
    """``domain``, ``name`` and ``version``. True iff the manifest holds a
    ``domain`` that was not refused."""
    domain_ok = False
    if "domain" in manifest:
        v = manifest["domain"]
        if not matches("domain", v):
            refuse("domain", f"{v!r} must be a string matching ^[a-z][a-z0-9_]*$")
        else:
            domain_ok = True

    if "name" in manifest:
        v = manifest["name"]
        if not isinstance(v, str) or is_blank(v):
            refuse("name", f"{v!r} must be a non-empty string (at least one character "
                   "that is neither whitespace nor a Unicode format character)")

    if "version" in manifest:
        v = manifest["version"]
        if not matches("version", v):
            refuse("version", f"{v!r} is not a SemVer version (contract 0.1 "
                   "accepts SemVer only, for example 1.0.0)")
    return domain_ok


def _check_describing_fields(manifest: dict, refuse) -> None:
    """``description``, ``documentation``, ``issue_tracker`` and ``codeowners``."""
    if "description" in manifest:
        v = manifest["description"]
        if not isinstance(v, str) or is_blank(v):
            refuse("description", f"{v!r} must be a non-empty string (at least one "
                   "character that is neither whitespace nor a Unicode format character)")
        elif not matches("description", v):
            refuse("description", f"{v!r} must be ONE line (it contains a line or "
                   "paragraph separator)")

    if "documentation" in manifest:
        v = manifest["documentation"]
        if not matches("documentation", v):
            refuse("documentation", f"{v!r} must be an https:// URL "
                   "(contract 0.1 accepts https only)")

    if "issue_tracker" in manifest:
        v = manifest["issue_tracker"]
        if not matches("issue_tracker", v):
            refuse("issue_tracker", f"{v!r} must be a URL (http:// or https://)")

    if "codeowners" in manifest:
        _check_codeowners(manifest["codeowners"], refuse)


def _check_codeowners(v: Any, refuse) -> None:
    if not isinstance(v, list):
        refuse("codeowners", f"{v!r} must be a list of '@user' or '@org/team' strings")
    else:
        for i, item in enumerate(v):
            if not matches("codeowner", item):
                refuse(f"codeowners[{i}]", f"{item!r} is not '@user' or '@org/team' "
                       "(must match ^@[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)?$)")


def _check_run_fields(manifest: dict, refuse) -> None:
    """What the plug-in needs and how it runs: ``requirements``, ``run``,
    ``isolation_floor`` and ``config_schema``."""
    if "requirements" in manifest:
        _check_requirements(manifest["requirements"], refuse)

    if "run" in manifest:
        _check_run(manifest["run"], refuse)

    if "isolation_floor" in manifest:
        v = manifest["isolation_floor"]
        if v not in ISOLATION_LEVELS:
            refuse("isolation_floor", f"{v!r} must be one of {list(ISOLATION_LEVELS)}")

    if "config_schema" in manifest:
        v = manifest["config_schema"]
        if not isinstance(v, dict):
            refuse("config_schema", f"must be a JSON Schema object, got "
                   f"{type(v).__name__}")


def _check_requirements(v: Any, refuse) -> None:
    if not isinstance(v, list):
        refuse("requirements", f"{v!r} must be a list of exact pins "
               "('name==version'; may be [])")
    else:
        for i, item in enumerate(v):
            if not matches("pin", item):
                refuse(f"requirements[{i}]", f"{item!r} is not an exact pin "
                       "'name==version' (contract 0.1 accepts == only)")
                continue
            raw_name = item.split("==", 1)[0]
            norm, _ = parse_pin(item)
            if norm in HOST_PROVIDED_PACKAGES:
                refuse(f"requirements[{i}]", f"{item!r} names {raw_name!r} "
                       f"(PEP 503: {norm!r}), "
                       f"a package the HOST provides ({', '.join(HOST_PROVIDED_PACKAGES)}); "
                       "a plug-in may not require it")


def _check_run(v: Any, refuse) -> None:
    if not isinstance(v, dict):
        refuse("run", f"{v!r} must be an object {{form, entry}}")
    else:
        for key in v:
            if key not in RUN_FIELDS:
                refuse(f"run.{key}", _describe_unknown_key(key, "run"))
        for key in RUN_FIELDS:
            if key not in v:
                refuse(f"run.{key}", "required field missing")
        if "form" in v:
            form = v["form"]
            if form in RUN_FORMS_RESERVED:
                refuse("run.form", f"{form!r} is reserved for v0.2; only "
                       f"'python' is valid in contract 0.1")
            elif form != RUN_FORM:
                refuse("run.form", f"{form!r} is not valid; only 'python' "
                       "is valid in contract 0.1")
        if "entry" in v:
            entry = v["entry"]
            if not matches("entry", entry):
                refuse("run.entry", f"{entry!r} is not of the form 'module:object' "
                       "(a Python entry-point object reference, for example "
                       "'hello_world.plugin:HelloWorld')")


def _check_declared_blocks(manifest: dict, domain_ok: bool, package: Any, refuse) -> None:
    """What the plug-in declares it uses: ``bus``, ``standard_questions`` and
    ``permissions``."""
    if "bus" in manifest:
        _validate_bus(manifest["bus"], manifest.get("domain") if domain_ok else None,
                      refuse)

    if "standard_questions" in manifest:
        _check_standard_questions(manifest["standard_questions"], package, refuse)

    if "permissions" in manifest:
        _validate_permissions(manifest["permissions"], refuse)


def _check_standard_questions(v: Any, package: Any, refuse) -> None:
    if not isinstance(v, str):
        refuse("standard_questions", f"{v!r} must be a string path")
    else:
        problem = _sq_path_problem(v)
        if problem is not None:
            refuse("standard_questions", f"{v!r} {problem}")
        elif package is NO_PACKAGE:
            refuse("standard_questions", f"{v!r} cannot be checked without "
                   "the package (validate with the PackageSource it came from)")
        elif not package.has_directory(v):
            refuse("standard_questions", f"{v!r} does not exist as a directory "
                   "inside the package")


def _check_fields_from_0_2(manifest: dict, defined: bool, package: Any,
                           out: "list[Refusal]") -> None:
    """``license`` and ``eula``, read only if the stated contract defines them."""
    if "license" in manifest and defined:
        problem = license_problem(manifest["license"])
        if problem is not None:
            out.append(Refusal("license", problem))

    if "eula" in manifest and defined:
        out.extend(_eula_refusals(manifest["eula"], package))


def _eula_refusals(v: Any, package: Any) -> "list[Refusal]":
    """The refusals of an ``eula`` value: of its path by shape, or else of the
    file it names inside the package, as the package reader refuses it."""
    problem = eula_path_problem(v)
    if problem is not None:
        return [Refusal("eula", problem)]
    if package is NO_PACKAGE:
        return [Refusal("eula", f"{v!r} cannot be checked without the package (validate with "
                        "the PackageSource it came from)")]
    try:
        read_eula(package, v)
    except ManifestRefused as exc:
        return exc.refusals
    return []


def _check_fields_from_0_3(manifest: dict, defined: bool, refuse) -> None:
    """``capabilities`` and ``warnings``, read only if the stated contract
    defines them."""
    if "capabilities" in manifest and defined:
        _validate_capabilities(manifest["capabilities"], refuse)

    if "warnings" in manifest and defined:
        _validate_warnings(manifest["warnings"], refuse)


def _check_may_not_embed(manifest: dict, defined: bool, refuse) -> None:
    # (0.4) [CXC-PC-V04-MAY-NOT-EMBED] rule (4): a JSON boolean and nothing else
    if "may_not_embed" in manifest and defined:
        v = manifest["may_not_embed"]
        if not isinstance(v, bool):
            refuse("may_not_embed", f"{v!r} must be a JSON boolean (true or false)")


def _check_ui(manifest: dict, defined: bool, out: "list[Refusal]", refuse) -> bool:
    """True iff the manifest holds a ``ui`` that was read and not refused."""
    # (0.5) [CXC-PC-V05-UI] rules (1) to (8)
    ui_valid = False
    if "ui" in manifest and defined:
        before = len(out)
        ui = manifest["ui"]                      # (0.6) home_network is checked on its own
        _validate_ui({k: v for k, v in ui.items() if k != UI_HOME_KEY}
                     if isinstance(ui, dict) else ui, refuse)
        ui_valid = len(out) == before
    return ui_valid


def _check_hosts(manifest: dict, host: str, section_validator: SectionValidator,
                 ui_valid: bool, refuse) -> None:
    """``hosts``: its shape, its keys, and the installing host's own section."""
    if "hosts" in manifest:
        v = manifest["hosts"]
        if not isinstance(v, dict):
            refuse("hosts", f"{v!r} must be an object with at least one host key")
        elif not v:
            refuse("hosts", "must have at least one host key (it is empty)")
        elif any(not matches("host_name", k) for k in v):
            for k in v:
                if not matches("host_name", k):
                    refuse(f"hosts.{k}", f"host name {k!r} is refused: a host name "
                           "matches ^[a-z][a-z0-9_]*$ and is never 'bus', 'code' or "
                           "'permission' (the prefixes of the built-in grant forms)")
        elif host not in v:
            refuse("hosts", f"not supported on host {host}")
        else:
            _check_own_host_section(manifest, v, host, section_validator, ui_valid, refuse)


def _check_own_host_section(manifest: dict, v: dict, host: str,
                            section_validator: SectionValidator, ui_valid: bool,
                            refuse) -> None:
    """The installing host's own section of the ``hosts`` object ``v``."""
    for r in section_validator(v[host]):
        field = f"hosts.{host}" + (f".{r.field}" if r.field else "")
        refuse(field, r.message)
    # every other host's section, and unknown host keys: IGNORED
    # (0.5) [CXC-PC-V05-HOST-SECTION-AGREEMENT]: the installing host's
    # OWN section is compared with the core ui; no other section is read
    if ui_valid and isinstance(v[host], dict):
        _check_ui_agreement(manifest["ui"], host, v[host], refuse)


def _check_fields_from_0_6(manifest: dict, defined: bool, refuse) -> None:
    """``notices`` and ``tab``, read only if the stated contract defines them, and
    ``ui.home_network``, which is refused naming 0.6 if it doesn't."""
    if "notices" in manifest and defined:
        _validate_notices(manifest["notices"], refuse)
    if "tab" in manifest and defined:
        _validate_tab(manifest["tab"], manifest, refuse)
    ui = manifest.get("ui")
    if not isinstance(ui, dict) or UI_HOME_KEY not in ui:
        return
    why = ui[UI_HOME_KEY]
    if not defined:
        refuse(f"ui.{UI_HOME_KEY}", "defined from contract 0.6; this manifest states contract "
                                    f"{manifest.get('contract')!r}, which does not define it")
    elif not matches("permission_purpose", why) or len(why) > HOME_REASON_MAX:
        refuse(f"ui.{UI_HOME_KEY}", f"{why!r} must be the reason that the consent shows: one "
                                    f"line of 1 to {HOME_REASON_MAX} characters, not blank")


def _validate_verbs(verbs: Any, refuse) -> None:
    """(0.7) ``verbs``: the verbs answered, asked and watched, each list optional, at most 16
    entries, none twice. Anything else is refused naming only the wrong entry."""
    if not isinstance(verbs, dict):
        refuse("verbs", f"{verbs!r} must be an object {{answers, asks, watches}}")
        return
    for key, entries in verbs.items():
        if key not in VERBS_KEYS:
            refuse(f"verbs.{key}", f"unknown key {key!r} in verbs (the keys are "
                                   f"{', '.join(VERBS_KEYS)})")
        elif not isinstance(entries, list):
            refuse(f"verbs.{key}", f"{entries!r} must be a list of verbs (may be [])")
        else:
            for i, entry in enumerate(entries[:VERBS_MAX + 1]):
                problem = _verb_problem(entries, i)
                if problem is not None:
                    refuse(f"verbs.{key}[{i}]", problem)


def _verb_problem(entries: list, i: int) -> "str | None":
    """Why entry ``i`` of a ``verbs`` list is refused, with the right form; None when it is
    right. A double or a 17th entry is only named."""
    entry = entries[i]
    if i >= VERBS_MAX:
        return f"is one too many: at most {VERBS_MAX} entries are allowed"
    if not matches("verb", entry):
        near = re.sub(r"[^a-z0-9_.-]+", "_", entry.lower()).strip("_") \
            if isinstance(entry, str) else ""
        right = near if matches("verb", near) else "decision_file"
        return f'{entry!r} is not a verb; write "{right}"'
    return "stands in the list twice" if entry in entries[:i] else None


def _validate_tab(tab: Any, manifest: dict, refuse) -> None:
    """(0.6) ``tab``: where the host shows the page, and the kind whose number stands on it."""
    if not isinstance(tab, dict):
        refuse("tab", f"{tab!r} must be an object {{after, badge}} (may be {{}})")
        return
    if "ui" not in manifest:
        refuse("tab", "needs the key ui: a tab shows the plug-in's page")
    for key, value in tab.items():
        if key not in TAB_KEYS:
            refuse(f"tab.{key}", f"unknown key {key!r} in tab (the keys are {', '.join(TAB_KEYS)})")
        elif not matches("notice_kind", value):
            refuse(f"tab.{key}", f"{value!r} must be a word like \"decisions\" (small letters, "
                                 "digits, _ and -, at most 32, a letter first)")
        elif key == "badge" and not _publishes_kind(manifest.get("notices", {}), value):
            refuse("tab.badge", f"{value!r} is not in notices.publishes")


def _publishes_kind(notices: Any, kind: str) -> bool:
    """True also when ``notices`` is refused itself, so that only that is named."""
    sent = notices.get("publishes", []) if isinstance(notices, dict) else None
    return not isinstance(sent, list) or kind in sent


def _validate_notices(notices: Any, refuse) -> None:
    """(0.6) ``notices``: the kinds sent and the entries read, each list optional."""
    if not isinstance(notices, dict):
        refuse("notices", f"{notices!r} must be an object {{publishes, subscribes}}")
        return
    for key, entries in notices.items():
        if key not in NOTICES_KEYS:
            refuse(f"notices.{key}", f"unknown key {key!r} in notices (the keys are "
                                     f"{', '.join(NOTICES_KEYS)})")
        elif not isinstance(entries, list):
            refuse(f"notices.{key}", f"{entries!r} must be a list of strings (may be [])")
        else:
            for i, entry in enumerate(entries[:NOTICES_MAX + 1]):
                problem = _notice_problem(key, entries, i)
                if problem is not None:
                    refuse(f"notices.{key}[{i}]", f"{entry!r} {problem}")


def _notice_problem(key: str, entries: list, i: int) -> "str | None":
    """Why entry ``i`` of the list ``key`` is refused, with the right form if it is the form."""
    entry = entries[i]
    if i >= NOTICES_MAX:
        return f"is one too many: at most {NOTICES_MAX} entries are allowed"
    if key == "subscribes" and not matches("notice_entry", entry):
        return ("is not notice/*, notice/*/<kind>, notice/<audience>/* or "
                'notice/<audience>/<kind>; write "notice/operator/mail"')
    if key == "publishes" and not matches("notice_kind", entry):
        last = entry.split("/")[-1].lower() if isinstance(entry, str) else ""
        return f'is not a kind; write "{last if matches("notice_kind", last) else "mail"}"'
    return "stands in the list twice" if entry in entries[:i] else None


def ui_port_arg_tokens(value: Any) -> "list[str] | None":
    """[CXC-PC-V05-UI] rule (6): the argv tokens of a ``port_arg`` value, or None
    when the value is neither a string nor a list. A string splits on runs of
    space and tab with no quote or escape processing; a list is its elements."""
    if isinstance(value, str):
        return re.findall(r"[^ \t]+", value)
    if isinstance(value, list):
        return list(value)
    return None


def _validate_ui(ui: Any, refuse) -> None:
    """[CXC-PC-V05-UI] rules (2) and (4) to (8): the shape of ``ui``."""
    if not isinstance(ui, dict):
        refuse("ui", f"{ui!r} must be an object {{port_arg, ui_path, health_path}}")
        return
    for key in ui:
        if key not in UI_KEYS:
            refuse(f"ui.{key}", f"unknown key {key!r} in ui (the keys are "
                                f"{', '.join(UI_KEYS)}; names are case-sensitive)")
    if "port_arg" not in ui:
        refuse("ui.port_arg", "required in ui")
    else:
        pa = ui["port_arg"]
        tokens = ui_port_arg_tokens(pa)
        if tokens is None:
            refuse("ui.port_arg", f"{pa!r} must be a string or a list of strings")
        elif isinstance(pa, list) and any(not isinstance(t, str) or not t for t in tokens):
            refuse("ui.port_arg", f"{pa!r} must be a list of non-empty strings")
        elif not tokens:
            refuse("ui.port_arg", f"{pa!r} must hold at least one token")
        elif not any(UI_PORT_PLACEHOLDER in t for t in tokens):
            refuse("ui.port_arg", f"{pa!r} must contain the literal placeholder "
                                  f"{UI_PORT_PLACEHOLDER} in some token")
    for key, needed in (("ui_path", True), ("health_path", False)):
        if key not in ui:
            if needed:
                refuse(f"ui.{key}", "required in ui")
            continue
        val = ui[key]
        if not isinstance(val, str) or not val.startswith("/"):
            refuse(f"ui.{key}", f"{val!r} must be a string starting with '/'")


def _check_ui_agreement(ui: dict, host: str, section: dict, refuse) -> None:
    """[CXC-PC-V05-HOST-SECTION-AGREEMENT]: for each of the three keys that the
    installing host's own section holds at its top level and the core ``ui``
    also holds, the values must agree. ``port_arg`` agrees by token sequence."""
    for key in UI_KEYS:
        if key not in ui or key not in section:
            continue
        if key == "port_arg":
            same = ui_port_arg_tokens(ui[key]) == ui_port_arg_tokens(section[key])
        else:
            same = ui[key] == section[key]
        if not same:
            refuse(f"hosts.{host}.{key}",
                   f"differs from ui.{key} (host {host}: {section[key]!r}, ui: "
                   f"{ui[key]!r}); the core ui is the single source, so a host "
                   f"section that repeats {key} must say the same")


def _is_exact_topic(ns: str) -> bool:
    """[CXC-PC-MANIFEST-FIELDS] qa-wave1-rulings G3: the namespace grammar, and
    composebus's own ``validate_pattern`` must accept it too."""
    if not matches("namespace", ns):
        return False
    if not all(NAMESPACE_SEGMENT_RE.fullmatch(seg) for seg in ns.split("/")):
        return False
    try:
        validate_pattern(ns)
    except ValueError:
        return False
    return True


def _topic_problem(ns: str) -> str:
    """Why ``ns``, which is no exact topic of a plug-in, is refused in ``bus``."""
    if ns.startswith("notice/"):
        return (f"{ns!r} is a notice: name it under the key notices (contract 0.6), "
                "not in bus")
    return (f"{ns!r} is not an exact topic: contract 0.1 "
            "namespaces are plugins/<domain>/<segment>[/<segment>...], each "
            "segment [A-Za-z0-9_-]+, single '/' separators, no wildcards "
            "(*, #, +), no '.' or '..' segments")


def _validate_bus(bus: Any, domain: "str | None", refuse) -> None:
    if not isinstance(bus, dict):
        refuse("bus", f"{bus!r} must be an object {{publishes, subscribes}}")
        return
    for key in bus:
        if key not in BUS_FIELDS:
            refuse(f"bus.{key}", _describe_unknown_key(key, "bus"))
    installed_types = message_type_names()
    for list_key in BUS_FIELDS:
        if list_key not in bus:
            refuse(f"bus.{list_key}", "required field missing (use [] for none)")
        elif not isinstance(bus[list_key], list):
            refuse(f"bus.{list_key}",
                   f"{bus[list_key]!r} must be a list of {{namespace, type}}")
        else:
            _validate_bus_list(f"bus.{list_key}", bus[list_key], domain, installed_types, refuse)


def _validate_bus_list(where: str, entries: list, domain: "str | None",
                       installed_types: "tuple[str, ...]", refuse) -> None:
    """One of the two lists of ``bus``: each entry by itself, then no pair twice."""
    seen: set = set()
    for i, entry in enumerate(entries):
        path = f"{where}[{i}]"
        if not isinstance(entry, dict):
            refuse(path, f"{entry!r} must be an object {{namespace, type}}")
            continue
        for key in entry:
            if key not in BUS_ENTRY_FIELDS:
                refuse(f"{path}.{key}", _describe_unknown_key(key, "bus-entry"))
        problems = {"namespace": _bus_namespace_problem(entry, domain),
                    "type": _bus_type_problem(entry, installed_types)}
        for key, problem in problems.items():
            if problem is not None:
                refuse(f"{path}.{key}", problem)
        if any(problems.values()):
            continue
        pair = (entry["namespace"], entry["type"])
        if pair in seen:
            refuse(path, f"duplicate {{namespace: {pair[0]!r}, type: {pair[1]!r}}} "
                         f"within {where}")
        seen.add(pair)


def _bus_namespace_problem(entry: dict, domain: "str | None") -> "str | None":
    """Why the ``namespace`` of a bus entry is refused; None when it isn't."""
    if "namespace" not in entry:
        return "required field missing"
    ns = entry["namespace"]
    if not isinstance(ns, str):
        return f"{ns!r} must be a string"
    if not _is_exact_topic(ns):
        return _topic_problem(ns)
    if domain is not None and ns.split("/")[1] != domain:
        return (f"{ns!r} is outside this plug-in's "
                f"own namespace plugins/{domain}/ (contract 0.1 allows only "
                f"namespaces under plugins/<domain>/)")
    return None


def _bus_type_problem(entry: dict, installed_types: "tuple[str, ...]") -> "str | None":
    """Why the ``type`` of a bus entry is refused; None when it isn't."""
    if "type" not in entry:
        return "required field missing"
    typ = entry["type"]
    if typ in BUS_TYPES_ALLOWED:
        return None
    if isinstance(typ, str) and typ in installed_types:
        return (f"{typ!r} is a composebus MessageType reserved "
                "to kernel/host traffic; a plug-in may declare STATE or EVENT only")
    return (f"{typ!r} is not a composebus MessageType "
            f"member (valid names: {', '.join(installed_types)}; a "
            "plug-in may declare STATE or EVENT only)")


def ipv6_rfc5952(text: str) -> "str | None":
    """The RFC 5952 section 4 canonical text of the IPv6 address ``text``, or
    None if ``text`` is not an IPv6 address. Computed HERE rather than taken
    from ``str(ipaddress.IPv6Address)``, whose output for some addresses
    differs between Python versions: leading zeros dropped, lowercase hex,
    the LONGEST run of two or more zero groups (the first on a tie) shortened
    to ``::``, a single zero group never shortened."""
    import ipaddress
    try:
        addr = ipaddress.IPv6Address(text)
    except ValueError:
        return None
    if "%" in text:
        return None                      # a scope id is not an address
    n = int(addr)
    groups = [(n >> (16 * (7 - i))) & 0xFFFF for i in range(8)]
    best_at, best_len, i = -1, 0, 0
    while i < 8:
        if groups[i] == 0:
            j = i
            while j < 8 and groups[j] == 0:
                j += 1
            if j - i > best_len:
                best_at, best_len = i, j - i
            i = j
        else:
            i += 1
    hexes = [f"{g:x}" for g in groups]
    if best_len < 2:
        return ":".join(hexes)
    return (":".join(hexes[:best_at]) + "::" + ":".join(hexes[best_at + best_len:]))


def permission_target_problem(target: object) -> "str | None":
    """Why ``target`` is not a valid ``permissions.network[].target``, or None
    ([CXC-PC-PERMISSIONS] network-entry). The pattern first (shared with the
    schema), then the one rule the schema cannot carry: a bracketed IPv6
    address must be RFC 5952 canonical, because grant strings are compared
    exactly for widening."""
    if not matches("permission_target", target):
        return (f"{target!r} is not a valid target: exactly 'any' alone, or a "
                "lowercase host name (LDH labels of 1 to 63 characters, at most 253 "
                "characters, no wildcard, no trailing '.', a final label that is not "
                "all-numeric), an IPv4 address (octets 0 to 255, no leading zeros), or a bracketed RFC 5952 canonical IPv6 address, each "
                "optionally followed by ':<port>' (1 to 65535, no leading zeros)")
    assert isinstance(target, str)
    if target.startswith("["):
        inner = target[1:target.index("]")]
        canon = ipv6_rfc5952(inner)
        if canon is None:
            return f"{target!r} is not a valid target: {inner!r} is not an IPv6 address"
        if canon != inner:
            return (f"{target!r} is not a valid target: the IPv6 address must be in "
                    f"RFC 5952 canonical form, [{canon}]")
    return None


def permission_path_problem(path: object) -> "str | None":
    """Why ``path`` is not a valid ``permissions.filesystem[].path``, or None
    ([CXC-PC-PERMISSIONS] filesystem-entry). The pattern first (shared with the
    schema), then the 4096-BYTE UTF-8 limit, which a JSON Schema cannot carry
    (``maxLength`` counts code points). The path is compared exactly; it is
    never resolved and never looked at on disk."""
    if not matches("permission_path", path):
        return (f"{path!r} is not a valid path: an absolute POSIX path starting "
                "with '/', with no empty, '.' or '..' segment, no trailing '/' "
                "(except '/' itself), and no '~', wildcard ('*', '?', '[') or "
                "control character")
    assert isinstance(path, str)
    try:
        size = len(path.encode("utf-8"))
    except UnicodeEncodeError:
        return f"{path!r} is not a valid path: it is not encodable as UTF-8"
    if size > PATH_MAX_UTF8_BYTES:
        return (f"path of {size} bytes is not a valid path: at most "
                f"{PATH_MAX_UTF8_BYTES} bytes in UTF-8")
    return None


def _purpose_problem(purpose: object) -> "str | None":
    if not isinstance(purpose, str) or is_blank(purpose):
        return (f"{purpose!r} must be a non-empty string (at least one character "
                "that is neither whitespace nor a Unicode format character)")
    if not matches("permission_purpose", purpose):
        return f"{purpose!r} must be ONE line (it contains a line or paragraph separator)"
    if len(purpose) > PURPOSE_MAX_CODE_POINTS:
        return (f"purpose of {len(purpose)} characters is too long: at most "
                f"{PURPOSE_MAX_CODE_POINTS}")
    return None


def _validate_permissions(perms: Any, refuse) -> None:
    """[CXC-PC-PERMISSIONS] shape, network-entry, filesystem-entry,
    purpose-rule, duplicates. Checks the DECLARATION only (never-verified)."""
    if not isinstance(perms, dict):
        refuse("permissions", f"{perms!r} must be an object {{network, filesystem}}")
        return
    for key in perms:
        if key not in PERMISSIONS_FIELDS:
            refuse(f"permissions.{key}", "unknown key — contract 0.1 permissions "
                   "declare only 'network' and 'filesystem'; refused")
    specs = (("network", NETWORK_ENTRY_FIELDS), ("filesystem", FILESYSTEM_ENTRY_FIELDS))
    for list_key, entry_fields in specs:
        if list_key not in perms:
            continue                     # absent means none declared
        entries = perms[list_key]
        if not isinstance(entries, list):
            refuse(f"permissions.{list_key}", f"{entries!r} must be a list "
                   f"of {{{', '.join(entry_fields)}}} (may be [])")
            continue
        seen: set = set()
        for i, entry in enumerate(entries):
            path = f"permissions.{list_key}[{i}]"
            if not isinstance(entry, dict):
                refuse(path, f"{entry!r} must be an object {{{', '.join(entry_fields)}}}")
                continue
            for key in entry:
                if key not in entry_fields:
                    refuse(f"{path}.{key}", "unknown key — contract 0.1 does not "
                           "define it; refused")
            ok = True
            for key in entry_fields:
                if key not in entry:
                    refuse(f"{path}.{key}", "required field missing")
                    ok = False
            if list_key == "network":
                if "direction" in entry and entry["direction"] not in NETWORK_DIRECTIONS:
                    refuse(f"{path}.direction", f"{entry['direction']!r} must be one "
                           f"of {list(NETWORK_DIRECTIONS)}")
                    ok = False
                if "target" in entry:
                    problem = permission_target_problem(entry["target"])
                    if problem is not None:
                        refuse(f"{path}.target", problem)
                        ok = False
                key_of = ("direction", "target")
            else:
                if "access" in entry and entry["access"] not in FILESYSTEM_ACCESS:
                    refuse(f"{path}.access", f"{entry['access']!r} must be one "
                           f"of {list(FILESYSTEM_ACCESS)}")
                    ok = False
                if "path" in entry:
                    problem = permission_path_problem(entry["path"])
                    if problem is not None:
                        refuse(f"{path}.path", problem)
                        ok = False
                key_of = ("path",)       # whatever its access
            if "purpose" in entry:
                problem = _purpose_problem(entry["purpose"])
                if problem is not None:
                    refuse(f"{path}.purpose", problem)
            if ok:
                ident = tuple(entry[k] for k in key_of)
                if ident in seen:
                    what = ", ".join(f"{k}: {entry[k]!r}" for k in key_of)
                    refuse(path, f"duplicate entry {{{what}}} within permissions.{list_key}")
                seen.add(ident)


# --------------------------------------------------------------------------- #
# (0.3) ``capabilities`` and ``warnings`` ([CXC-PC-V03-CAPABILITIES],
# [CXC-PC-V03-WARNINGS]): declared, shown and never enforced.
# --------------------------------------------------------------------------- #
def _validate_capabilities(value: Any, refuse) -> None:
    if not isinstance(value, list):
        refuse("capabilities", f"{value!r} must be a list of capability tokens")
        return
    if len(value) > CAPABILITIES_MAX:
        refuse("capabilities", f"{len(value)} entries; at most {CAPABILITIES_MAX} are allowed")
    seen: "set[str]" = set()
    for i, tok in enumerate(value):
        path = f"capabilities[{i}]"
        if not isinstance(tok, str):
            refuse(path, f"{tok!r} must be a string")
        elif not matches("capability_token", tok):
            refuse(path, f"{tok!r} is not a capability token (^[a-z][a-z0-9-]{{0,63}}$)")
        elif tok in seen:
            refuse(path, f"duplicate capability {tok!r}")
        else:
            seen.add(tok)


def warning_problem(entry: Any) -> "list[tuple[str, str]]":
    """The refusals of ONE warning object under the grammar of
    [CXC-PC-V03-WARNINGS] rules (2) to (5), as (relative field, message); the
    same grammar binds a HOST warning ([CXC-PC-V03-HOST-POLICY-HOOK])."""
    out: "list[tuple[str, str]]" = []
    if not isinstance(entry, dict):
        return [("", f"{entry!r} must be an object with the keys id, title and text")]
    for k in entry:
        if k not in WARNING_KEYS:
            out.append((str(k), "unknown key — a warning has only id, title and text"))
    for k in WARNING_KEYS:
        if k not in entry:
            out.append((k, "required key missing"))
    if "id" in entry and not matches("warning_id", entry["id"]):
        out.append(("id", f"{entry['id']!r} must be a string matching ^[a-z][a-z0-9_-]{{0,63}}$"))
    if "title" in entry:
        t = entry["title"]
        if not isinstance(t, str) or not matches("warning_title", t):
            out.append(("title", f"{t!r} must be a non-empty one-line string"))
        elif len(t) > WARNING_TITLE_MAX:
            out.append(("title", f"{len(t)} code points; at most {WARNING_TITLE_MAX} are allowed"))
    if "text" in entry:
        t = entry["text"]
        if not isinstance(t, str) or not matches("warning_text", t):
            out.append(("text", "must be a non-blank string with no control character "
                                "other than line feed"))
        elif len(t) > WARNING_TEXT_MAX:
            out.append(("text", f"{len(t)} code points; at most {WARNING_TEXT_MAX} are allowed"))
    return out


def _validate_warnings(value: Any, refuse) -> None:
    if not isinstance(value, list):
        refuse("warnings", f"{value!r} must be a list of {{id, title, text}} objects")
        return
    if len(value) > WARNINGS_MAX:
        refuse("warnings", f"{len(value)} entries; at most {WARNINGS_MAX} are allowed")
    seen: "set[str]" = set()
    for i, entry in enumerate(value):
        for rel, msg in warning_problem(entry):
            refuse(f"warnings[{i}]" + (f".{rel}" if rel else ""), msg)
        wid = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(wid, str) and matches("warning_id", wid):
            if wid in seen:
                refuse(f"warnings[{i}].id", f"duplicate warning id {wid!r}")
            seen.add(wid)


# --------------------------------------------------------------------------- #
# (0.3) The grant-free config advisory ([CXC-PC-V03-GRANT-FREE-CONFIG]): a
# structural author aid over the DECLARED names and formats of ``config_schema``.
# It never refuses and proves nothing.
# --------------------------------------------------------------------------- #
#: rule "Name tokens": compared by exact equality, never as a substring
GRANT_NAME_TOKENS = ("namespace", "topic", "host", "hostname", "ip", "url", "uri",
                     "endpoint", "path", "dir", "directory", "folder", "filename",
                     "filepath", "grant", "permission", "permissions")
#: rule "Formats"
GRANT_FORMATS = ("hostname", "idn-hostname", "ipv4", "ipv6", "uri", "uri-reference",
                 "iri", "iri-reference", "uri-template")
ADVISORY_CODE = "config-grant-bearing"
ADVISORY_TEXT = "this config field looks grant-bearing"
#: [CXC-PC-V03-RULING-TOKENIZER]: split at each lower-to-upper boundary AND at each
#: upper-to-upper-then-lower boundary (IPAddress gives IP and Address), THEN lower-case
_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NAME_SPLIT_RE = re.compile(r"[_\-. ]+")


def name_tokens(name: str) -> "list[str]":
    """A property name split at ``_``, ``-``, ``.``, spaces, each lower-to-upper
    boundary and each upper-to-upper-then-lower boundary, THEN lower-cased
    ([CXC-PC-V03-RULING-TOKENIZER])."""
    return [t.lower() for t in _NAME_SPLIT_RE.split(_CAMEL_RE.sub(" ", name)) if t]


def _pointer(base: str, *parts: str) -> str:
    esc = (p.replace("~", "~0").replace("/", "~1") for p in parts)
    return "/".join([base, *esc])


def config_advisories(config_schema: Any) -> "tuple[Advisory, ...]":
    """One :class:`Advisory` per grant-bearing property or format found by
    walking ``config_schema`` (rule "Walk"); in walk order, never duplicated."""
    found: "dict[str, list[str]]" = {}

    def note(pointer: str, why: str) -> None:
        found.setdefault(pointer, [])
        if why not in found[pointer]:
            found[pointer].append(why)

    def walk(schema: Any, pointer: str) -> None:
        if not isinstance(schema, dict):
            return
        fmt = schema.get("format")
        if isinstance(fmt, str) and fmt in GRANT_FORMATS:
            note(pointer, f"format {fmt!r}")
        props = schema.get("properties")
        if isinstance(props, dict):
            for name, sub in props.items():
                p = _pointer(pointer, "properties", str(name))
                for tok in name_tokens(str(name)):
                    if tok in GRANT_NAME_TOKENS:
                        note(p, f"name token {tok!r}")
                walk(sub, p)
        # a patternProperties key is a pattern, not a name: its schema is walked only
        pp = schema.get("patternProperties")
        if isinstance(pp, dict):
            for pat_, sub in pp.items():
                walk(sub, _pointer(pointer, "patternProperties", str(pat_)))
        for key in ("additionalProperties", "items", "not", "if", "then", "else"):
            walk(schema.get(key), _pointer(pointer, key))
        for key in ("prefixItems", "allOf", "anyOf", "oneOf"):
            lst = schema.get(key)
            if isinstance(lst, list):
                for i, sub in enumerate(lst):
                    walk(sub, _pointer(pointer, key, str(i)))
        for key in ("$defs", "definitions"):
            defs = schema.get(key)
            if isinstance(defs, dict):
                for name, sub in defs.items():
                    walk(sub, _pointer(pointer, key, str(name)))
        if isinstance(schema.get("items"), list):          # draft-07 tuple form
            for i, sub in enumerate(schema["items"]):
                walk(sub, _pointer(pointer, "items", str(i)))

    walk(config_schema, "config_schema")
    return tuple(Advisory(ADVISORY_CODE, ptr, f"{ADVISORY_TEXT}: {'; '.join(why)}")
                 for ptr, why in found.items())


# --------------------------------------------------------------------------- #
# The shipped JSON Schema, BUILT from the same constants as the validator.
# --------------------------------------------------------------------------- #
#: one shipped schema per contract, chosen by a manifest's OWN ``contract``
#: (a manifest is read by the contract it states). The 0.1 file is
#: byte-identical to compose-plugins 0.1.0's.
SCHEMA_RESOURCES = {"0.1": "manifest-0.1.schema.json", "0.2": "manifest-0.2.schema.json",
                    "0.3": "manifest-0.3.schema.json", "0.4": "manifest-0.4.schema.json",
                    "0.5": "manifest-0.5.schema.json", "0.6": "manifest-0.6.schema.json",
                    "0.7": "manifest-0.7.schema.json"}
#: the schema of the contract this library implements
SCHEMA_RESOURCE = SCHEMA_RESOURCES[HOST_CONTRACT]
#: the fields each shipped schema carries beyond contract 0.1's
_SCHEMA_FIELDS_FROM = {"0.1": (), "0.2": FIELDS_FROM_0_2,
                       "0.3": FIELDS_FROM_0_2 + FIELDS_FROM_0_3,
                       "0.4": FIELDS_FROM_0_2 + FIELDS_FROM_0_3 + FIELDS_FROM_0_4,
                       "0.5": FIELDS_FROM_0_2 + FIELDS_FROM_0_3 + FIELDS_FROM_0_4
                       + FIELDS_FROM_0_5,
                       "0.6": FIELDS_FROM_0_2 + FIELDS_FROM_0_3 + FIELDS_FROM_0_4
                       + FIELDS_FROM_0_5 + FIELDS_FROM_0_6,
                       "0.7": FIELDS_FROM_0_2 + FIELDS_FROM_0_3 + FIELDS_FROM_0_4
                       + FIELDS_FROM_0_5 + FIELDS_FROM_0_6 + FIELDS_FROM_0_7}

#: the rules a JSON Schema cannot express; the validator alone enforces them
SCHEMA_INEXPRESSIBLE = (
    "bus namespaces under plugins/<THIS manifest's domain>/ (needs the domain value)",
    "the installing host's own key in hosts, and that host's validation of its "
    "own section (needs the installing host)",
    "standard_questions naming a directory that exists inside the package, "
    "case-exactly and without leaving it through a symlink (needs the package)",
    "which refusal text a refused key gets (reserved vs unknown)",
    "reader rules applied before JSON exists: UTF-8, no duplicate keys, finite "
    "numbers only, at most 256 KiB, nesting at most 64 levels, manifest.json "
    "not a symlink",
    "a bracketed IPv6 permissions.network target in RFC 5952 canonical form "
    "(needs an address parse; the schema checks lowercase hex and ':' only)",
    "a permissions.filesystem path of at most 4096 bytes in UTF-8 (maxLength "
    "counts code points)",
    "no duplicate permissions entry (the same direction and target within "
    "network; the same path, whatever its access, within filesystem)",
    # ---- (0.2) the three rules below are in the 0.2 schema only ----
    "license and eula are defined from contract 0.2: a manifest that states an "
    "earlier contract and carries either is refused naming the key (a cross-field "
    "rule)",
    "license holding an SPDX license expression of ASCII characters (the "
    "expression grammar is a function, not one pattern; ids are not looked up in "
    "the SPDX License List)",
    "eula naming, in at most 255 bytes of UTF-8, a regular file inside the package, "
    "not a symlink and not reached through one, holding 1 to 262144 bytes of UTF-8 "
    "text with no byte-order mark, no control character other than tab, line feed "
    "and carriage return, no bidirectional control character, and not only "
    "whitespace (needs the package)",
    # ---- (0.3) the rules below are in the 0.3 schema only ----
    "capabilities and warnings are defined from contract 0.3: a manifest that "
    "states an earlier contract and carries either is refused naming the key (a "
    "cross-field rule)",
    "a warning title of at most 120 code points and a warning text of at most 2000 "
    "code points (maxLength counts code points; the validator counts them the same "
    "way), a warning id unique within warnings (uniqueItems compares whole "
    "objects), and a capability token not repeated",
    # ---- (0.4) the rule below is in the 0.4 schema only ----
    "may_not_embed is defined from contract 0.4: a manifest that states an "
    "earlier contract and carries it is refused naming the key (a cross-field "
    "rule)",
    # ---- (0.5) the rules below are in the 0.5 schema only ----
    "ui is defined from contract 0.5: a manifest that states an earlier contract "
    "and carries it is refused naming the key (a cross-field rule); a port_arg "
    "list must hold a {port} placeholder in at least one element, and a port_arg "
    "string is split into tokens on spaces and tabs; and a value that a host "
    "section repeats from ui must be the same (a port_arg by token sequence), "
    "which is checked against the installing host's own section only",
    # ---- (0.6) the rule below is in the 0.6 schema only ----
    "notices is defined from contract 0.6: a manifest that states an earlier "
    "contract and carries it is refused naming the key (a cross-field rule); so are "
    "tab and ui.home_network; and tab.badge is a kind from notices.publishes",
    # ---- (0.7) the rule below is in the 0.7 schema only ----
    "verbs is defined from contract 0.7: a manifest that states an earlier contract and "
    "carries it is refused naming the key (a cross-field rule); and each verb of "
    "verbs.answers has one owner on a host (needs the host)",
)


#: how many SCHEMA_INEXPRESSIBLE entries each contract's schema lists
_INEXPRESSIBLE_COUNT = {"0.1": 8, "0.2": 11, "0.3": len(SCHEMA_INEXPRESSIBLE) - 4,
                        "0.4": len(SCHEMA_INEXPRESSIBLE) - 3,
                        "0.5": len(SCHEMA_INEXPRESSIBLE) - 2,
                        "0.6": len(SCHEMA_INEXPRESSIBLE) - 1,
                        "0.7": len(SCHEMA_INEXPRESSIBLE)}


def build_schema(contract: str = HOST_CONTRACT) -> dict:
    """The manifest JSON Schema of ``contract`` ("0.1" to "0.6"), from
    :data:`PATTERNS` and the field tuples. The 0.1 schema is exactly the one
    compose-plugins 0.1.0 shipped."""
    if contract not in SCHEMA_RESOURCES:
        raise ValueError(f"no shipped schema for contract {contract!r} "
                         f"(shipped: {sorted(SCHEMA_RESOURCES)})")
    inexpressible = SCHEMA_INEXPRESSIBLE[:_INEXPRESSIBLE_COUNT[contract]]
    extra_fields = _SCHEMA_FIELDS_FROM[contract]

    def pat(rule: str, **extra) -> dict:
        return {"type": "string", "pattern": PATTERNS[rule], **extra}

    bus_list = {
        "type": "array", "uniqueItems": True,
        "items": {"type": "object", "additionalProperties": False,
                  "required": list(BUS_ENTRY_FIELDS),
                  "properties": {"namespace": pat("namespace"),
                                 "type": {"enum": list(BUS_TYPES_ALLOWED)}}},
    }
    purpose = pat("permission_purpose", maxLength=PURPOSE_MAX_CODE_POINTS)
    network_entry = {"type": "object", "additionalProperties": False,
                     "required": list(NETWORK_ENTRY_FIELDS),
                     "properties": {"direction": {"enum": list(NETWORK_DIRECTIONS)},
                                    "target": pat("permission_target"),
                                    "purpose": purpose}}
    filesystem_entry = {"type": "object", "additionalProperties": False,
                        "required": list(FILESYSTEM_ENTRY_FIELDS),
                        "properties": {"path": pat("permission_path"),
                                       "access": {"enum": list(FILESYSTEM_ACCESS)},
                                       "purpose": purpose}}
    major, minor = (int(x) for x in contract.split("."))
    out = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": f"compose-plugins manifest.json, contract {contract}",
        "description": (
            "The static, host-neutral plug-in manifest of [SPEC:CXC-PLUGIN-CONTRACT] "
            f"v{contract}. GENERATED from compose_plugins.manifest (build_schema); "
            "the validator there is AUTHORITATIVE and uses the same patterns. Patterns "
            "are written to mean the same under ECMA-262 (with the u flag) and Python "
            f"re; whitespace and Unicode format (Cf) sets are frozen at Unicode "
            f"{UNICODE_VERSION_FROZEN}. Rules this schema cannot express: "
            + "; ".join(f"({i}) {r}" for i, r in enumerate(inexpressible, 1)) + "."),
        "x-compose-plugins-contract": contract,
        "type": "object",
        "additionalProperties": False,
        "required": list(REQUIRED_FIELDS + GENERATED_FIELDS),
        "properties": {
            "contract": {"type": "string",
                         "enum": [f"{major}.{m}" for m in range(minor + 1)]},
            "domain": pat("domain"),
            "name": pat("name"),
            "version": pat("version"),
            "description": pat("description"),
            "documentation": pat("documentation"),
            "issue_tracker": pat("issue_tracker"),
            "codeowners": {"type": "array", "items": pat("codeowner")},
            "requirements": {"type": "array", "items": pat("requirement")},
            "run": {"type": "object", "additionalProperties": False,
                    "required": list(RUN_FIELDS),
                    "properties": {"form": {"const": RUN_FORM},
                                   "entry": pat("entry")}},
            "isolation_floor": {"enum": list(ISOLATION_LEVELS)},
            "config_schema": {"type": "object"},
            "bus": {"type": "object", "additionalProperties": False,
                    "required": list(BUS_FIELDS),
                    "properties": {"publishes": {"$ref": "#/$defs/busList"},
                                   "subscribes": {"$ref": "#/$defs/busList"}}},
            "standard_questions": pat("standard_questions"),
            "permissions": {"type": "object", "additionalProperties": False,
                            "properties": {
                                "network": {"type": "array",
                                            "items": {"$ref": "#/$defs/networkPermission"}},
                                "filesystem": {"type": "array",
                                               "items": {"$ref": "#/$defs/filesystemPermission"}}}},
            "hosts": {"type": "object", "minProperties": 1,
                      "propertyNames": {"pattern": PATTERNS["host_name"]}},
        },
        "$defs": {"busList": bus_list, "networkPermission": network_entry,
                  "filesystemPermission": filesystem_entry},
    }
    new = {"license": {"type": "string", "minLength": 1, "maxLength": LICENSE_MAX_CHARS},
           "eula": pat("eula"),
           "capabilities": {"type": "array", "maxItems": CAPABILITIES_MAX,
                            "uniqueItems": True, "items": pat("capability_token")},
           "warnings": {"type": "array", "maxItems": WARNINGS_MAX,
                        "items": {"type": "object", "additionalProperties": False,
                                  "required": list(WARNING_KEYS),
                                  "properties": {
                                      "id": pat("warning_id"),
                                      "title": pat("warning_title",
                                                   maxLength=WARNING_TITLE_MAX),
                                      "text": pat("warning_text",
                                                  maxLength=WARNING_TEXT_MAX)}}},
           "may_not_embed": {"type": "boolean"},
           "verbs": {"type": "object", "additionalProperties": False,
                     "properties": {key: {"type": "array", "maxItems": VERBS_MAX,
                                          "uniqueItems": True, "items": pat("verb")}
                                    for key in VERBS_KEYS}},
           "notices": {"type": "object", "additionalProperties": False,
                       "properties": {
                           key: {"type": "array", "maxItems": NOTICES_MAX,
                                 "uniqueItems": True, "items": pat(rule)}
                           for key, rule in zip(NOTICES_KEYS, ("notice_kind", "notice_entry"))}},
           "ui": {"type": "object", "additionalProperties": False,
                  "required": list(UI_REQUIRED_KEYS),
                  "properties": {
                      "port_arg": {"oneOf": [
                          {"type": "string", "pattern": r"\{port\}"},
                          {"type": "array", "minItems": 1,
                           "items": {"type": "string", "minLength": 1},
                           "contains": {"type": "string", "pattern": r"\{port\}"}}]},
                      "ui_path": {"type": "string", "pattern": "^/"},
                      "health_path": {"type": "string", "pattern": "^/"}}}}
    if "tab" in extra_fields:
        new["tab"] = {"type": "object", "additionalProperties": False,
                      "properties": {key: pat("notice_kind") for key in TAB_KEYS}}
        new["ui"]["properties"][UI_HOME_KEY] = pat("permission_purpose",
                                                   maxLength=HOME_REASON_MAX)
        out["dependentRequired"] = {"tab": ["ui"]}
    if extra_fields:
        # after standard_questions, as the 0.2 schema has always placed them
        props = {}
        for k, v in out["properties"].items():
            props[k] = v
            if k == "standard_questions":
                props.update({f: new[f] for f in extra_fields})
        out["properties"] = props
    return out


def render_schema_file(contract: str = HOST_CONTRACT) -> str:
    """The exact text of the shipped schema file of ``contract``."""
    return json.dumps(build_schema(contract), indent=2, ensure_ascii=True) + "\n"


def schema(contract: str = HOST_CONTRACT) -> dict:
    """The shipped manifest JSON Schema of ``contract`` ([CXC-PC-MANIFEST-FILE]);
    by default the one of the contract this library implements."""
    if contract not in SCHEMA_RESOURCES:
        raise ValueError(f"no shipped schema for contract {contract!r} "
                         f"(shipped: {sorted(SCHEMA_RESOURCES)})")
    text = resources.files("compose_plugins.schema").joinpath(SCHEMA_RESOURCES[contract]) \
        .read_text(encoding="utf-8")
    return json.loads(text)


def schema_contract(manifest: Any) -> str:
    """The shipped contract whose schema reads ``manifest``: the manifest's
    OWN ``contract`` (a manifest is read by the contract it states); a
    same-MAJOR lower MINOR with no file of its own ("0.0") reads with the
    lowest shipped schema of that MAJOR. A missing, malformed or unshipped
    contract gets this library's own schema, whose contract enum refuses it."""
    c = manifest.get("contract") if isinstance(manifest, dict) else None
    if isinstance(c, str) and c in SCHEMA_RESOURCES:
        return c
    try:
        major, minor = parse_contract(c)
    except Exception:              # noqa: BLE001 - malformed: the host's schema refuses it
        return HOST_CONTRACT
    host_major, host_minor = parse_contract(HOST_CONTRACT)
    if major == host_major and minor <= host_minor:
        same = sorted((parse_contract(k), k) for k in SCHEMA_RESOURCES
                      if parse_contract(k)[0] == major and parse_contract(k)[1] >= minor)
        if same:
            return same[0][1]
    return HOST_CONTRACT


def schema_for(manifest: Any) -> dict:
    """The shipped schema selected by the manifest's own ``contract``."""
    return schema(schema_contract(manifest))


__all__ = [
    "BUS_TYPES_ALLOWED", "BUS_TYPES_RESERVED", "CORE_FIELDS", "GENERATED_FIELDS",
    "HA_OTHER_NAMES_RESERVED", "HA_RESERVED_KEYS", "HOST_PROVIDED_PACKAGES",
    "FIELDS_FROM_0_2", "FIELDS_FROM_0_3", "FIELDS_FROM_0_4", "FIELDS_FROM_0_5", "FIELDS_FROM_0_6",
    "FIELDS_FROM_0_7", "VERBS_KEYS", "VERBS_MAX", "UI_KEYS", "ui_port_arg_tokens", "Advisory", "config_advisories", "warning_problem",
    "name_tokens", "GRANT_NAME_TOKENS", "GRANT_FORMATS", "CAPABILITY_AGENT_MESSAGING",
    "CAPABILITIES_MAX", "WARNINGS_MAX", "WARNING_KEYS", "LICENSE_MAX_CHARS", "LICENSE_RESERVED_WORDS", "license_problem",
    "Manifest", "NO_PACKAGE", "OPTIONAL_FIELDS", "OTHER_RESERVED_KEYS",
    "PATTERNS", "REQUIRED_FIELDS", "SCHEMA_INEXPRESSIBLE", "SectionValidator",
    "BUS_GRANT_RE", "CODE_GRANT_RE", "RESERVED_HOST_NAMES", "build_schema",
    "SCHEMA_RESOURCES", "schema_contract", "schema_for",
    "CONTROL_RANGES", "FILESYSTEM_ACCESS", "FILESYSTEM_ENTRY_FIELDS",
    "NETWORK_DIRECTIONS", "NETWORK_ENTRY_FIELDS", "PATH_MAX_UTF8_BYTES",
    "PERMISSIONS_FIELDS", "PURPOSE_MAX_CODE_POINTS", "ipv6_rfc5952",
    "permission_path_problem", "permission_target_problem",
    "check_bus_type_vocabulary", "check_host_name",
    "has_line_break", "is_blank", "is_notice", "matches", "notice_covers", "parse_pin",
    "render_schema_file",
    "message_type_names", "normalize_requirement_name", "schema",
    "validate_manifest",
]
