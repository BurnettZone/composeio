"""The plug-in list ([SPEC:CXC-PLIST], spec 102): read a list of plug-ins from
the sources a host names, mark each entry, and download one artifact.

* There is NO default list source: no constant, setting or environment
  variable names one. A list is read only from a :class:`ListSource` the host
  passes, and every address is ``https``.
* The one object that touches the network is the transport (a callable,
  :func:`https_transport` by default). It sends no credential of any kind: no
  token, cookie, ``Authorization`` or ``Proxy-Authorization`` header; it reads
  no netrc and no proxy setting.
* A list is input from another program: it is read within fixed limits and
  parsed as strictly as a manifest. One bad entry never stops the others.
* :func:`fetch_entry` downloads only a GitHub release asset of the entry's
  own repository, checks its sha256 before the file is opened as a zip, and
  compares the wheel's manifest with the entry. It installs nothing: an
  install from the list goes through ``prepare_install`` / ``install`` and
  their consent, as by hand.

The limits below are module constants, read when used (a test patches them);
they are not public API. The clock is :func:`now`; the transport's deadline takes
its own clock and timer from :func:`_deadline_clock`.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import socket
import stat
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field, replace
from http.client import HTTPSConnection
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlsplit

from .errors import ContractVersionRefused, PluginContractRefusal
from .manifest import matches
from .package import (
    MAX_NESTING_DEPTH, _finite_float, _nesting_depth_exceeds, _reject_constant,
    _reject_duplicate_keys, read_manifest,
)
from .version import HOST_CONTRACT, check_contract

logger = logging.getLogger(__name__)

LIST_TIMEOUT_S = 10.0
FETCH_TIMEOUT_S = 60.0
MAX_LIST_BYTES = 1048576
MAX_ENTRIES = 500
MAX_ARTIFACT_BYTES = 67108864
MAX_REDIRECTS = 5
LIST_TTL_S = 300.0
LIST_FAILURE_TTL_S = 30.0
STAGED_MAX_AGE_S = 86400.0
MAX_HOST_CHARS = 253

TRANSPORT_CODES = ("unreachable", "timeout", "http-status", "not-https", "redirect-limit",
                   "too-large")
STATUSES = ("runnable", "blocked", "invalid")
PLATFORMS = ("linux", "macos", "windows")

_REDIRECTS = (301, 302, 303, 307, 308)
_HEADERS = {"Accept": "*/*", "Accept-Encoding": "identity", "User-Agent": "compose-plugins",
            "Connection": "close"}
_BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_PART = r"[A-Za-z0-9._-]{1,100}"
_REPO_RE = re.compile(rf"({_PART})/({_PART})")
_SEG = r"[A-Za-z0-9._+-]{1,200}"
_ARTIFACT_RE = re.compile(rf"https://github\.com/({_PART}/{_PART})/releases/download/({_SEG})/({_SEG})")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_STAGED_RE = re.compile(r"[0-9a-f]{64}\.whl")
_NUMBER = r"(0|[1-9][0-9]{0,8})"            # at most 9 digits, so int() is never asked for more
_CONTRACT_RE = re.compile(rf"{_NUMBER}\.{_NUMBER}")
_PYTHON_RE = re.compile(rf">={_NUMBER}\.{_NUMBER}")
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")      # an unknown key a refusal may name
_SHA_EXAMPLE = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def now() -> float:
    """The clock of the list cache and of the staging clean-up (a test patches it)."""
    return time.time()


def _bad_char(ch: str) -> bool:
    return unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") or ch in _BIDI


def writable(text: str) -> bool:
    """True iff ``text`` can be written as UTF-8, the encoding of every page (a lone
    surrogate cannot)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def plain_line(text: str) -> bool:
    """True iff ``text`` is one line with no control or bidirectional control character."""
    return not any(_bad_char(ch) for ch in text)


def one_line(text: object, limit: int = 500) -> str:
    """``text`` as one line: runs of white space become one space, control and
    bidirectional control characters go, and it is cut to ``limit`` (:func:`_cut`)."""
    s = " ".join(str(text).split())
    return _cut("".join(ch for ch in s if not _bad_char(ch)), limit)


def _cut(text: str, limit: int) -> str:
    """The first ``limit`` characters of ``text``, or fewer: a redaction marker that the
    cut would split is left out whole."""
    if len(text) <= limit:
        return text
    for found in _MARKER_RE.finditer(text):
        if found.start() < limit < found.end():
            return text[:found.start()]
    return text[:limit]


def _short(value: object) -> str:
    try:
        return _clean(json.dumps(value), 60)
    except (TypeError, ValueError):
        return _clean(repr(value), 60)


def _address(safe: str) -> str:
    """An address already made safe, quoted for a refusal. The address is cut and quoted
    after, so the quote closes; the limit leaves a usual address and its markers whole."""
    return json.dumps(_clean(safe, 200))


# --------------------------------------------------------------------------- #
# No credential or signed query in any text. A refusal's texts are built from
# known parts: its code, addresses rendered by safe_url, the class name of an
# underlying exception, the listed fields of the standard library's own
# exceptions, and numbers the library measured. The text of a transport's
# exception, of a server's header or of a list is never quoted. The cleaning of
# URLs in a text (_clean) is a second net only: nothing rests on it.
# --------------------------------------------------------------------------- #
_NO_USER, _NO_QUERY = "<user removed>", "?<query removed>"
_NO_FRAGMENT, _NO_ADDRESS = "#<fragment removed>", "<address removed>"
_MARKER_RE = re.compile("|".join(map(re.escape, (_NO_USER, _NO_QUERY, _NO_FRAGMENT, _NO_ADDRESS))))
_HOST_PORT_RE = re.compile(r"(\[[^\]]*\]|[^:\[\]]*)(?::[0-9]{0,5})?")
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
# the characters RFC 3986 allows in a URI
_URI_RE = re.compile(r"[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*")
# a second URL with a user part, inside the path of another
_USER_INSIDE_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*@")
# A URL inside a message (the markers are part of it, so a second pass changes nothing),
# else a user part or a query that stands without its scheme. The user part is the whole
# word up to its last "@", whatever a password holds; only a word in which "scheme://"
# comes before any other ":" or "@" is left to the URL rule.
_IN_TEXT_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://(?:<(?:user|query|fragment) removed>|\S)*)"
    r"|((?<!\S)(?![^\s@:]*(?<=[A-Za-z]):\/\/)\S*@)"
    r"|\?(?!<query removed>)[^\s'\")<]*[^\s'\")<>\]},.:;]")
# Punctuation that closes what a URL stands in (a marker's own ">" is not one).
_CLOSERS = "\"')]}>,.:;"


def safe_url(url: object) -> str:
    """``url`` with its scheme, host, port and path. A user part, a query and a fragment
    are each replaced by a marker. An address that does not render cleanly is replaced
    whole (``<address removed>``): it is neither ``scheme://host[:port][path]`` nor a path
    that starts with one ``/``; it holds a space or another character RFC 3986 forbids; its
    host is longer than MAX_HOST_CHARS; its host and port cannot be told from a user part
    (``https://name:password/...``); or its path holds a URL with a user part."""
    if not isinstance(url, str):
        return f"<{type(url).__name__}, not an address>"
    url = str.__str__(url)          # the value itself, whatever a subclass would show
    if not _URI_RE.fullmatch(_MARKER_RE.sub("", url)):
        return _NO_ADDRESS
    scheme = _SCHEME_RE.match(url)
    if scheme:
        authority = re.match(r"[^/?#]*", url[scheme.end():]).group()
        host = _HOST_PORT_RE.fullmatch(authority.rpartition("@")[2].replace(_NO_USER, ""))
        if host is None or not 0 < len(host.group(1)) <= MAX_HOST_CHARS:
            return _NO_ADDRESS
        path = re.match(r"[^?#]*", url[scheme.end() + len(authority):]).group()
        if _USER_INSIDE_RE.search(path):
            return _NO_ADDRESS
    elif url[:1] != "/" or url[:2] == "//":
        return _NO_ADDRESS
    return _without_parts(url)


def _without_parts(url: str) -> str:
    """``url`` without its user part, query and fragment: what :func:`safe_url` does to an
    address it can render, and all that the second net does to a URL inside a text."""
    scheme = re.match(r"(?:[A-Za-z][A-Za-z0-9+.-]*:)?//", url)
    start = scheme.end() if scheme else 0
    authority = re.match(r"[^/?#]*", url[start:]).group()
    rest = url[start + len(authority):]
    _, at, host = authority.rpartition("@")
    stray_at = "@" in url and not at and (not scheme or not authority)
    if stray_at or not _HOST_PORT_RE.fullmatch(host.replace(_NO_USER, "")):
        return _NO_ADDRESS
    before_fragment, fragment, _ = rest.partition("#")
    path, query, _ = before_fragment.partition("?")
    return (url[:start] + (_NO_USER if at else "") + host + path + (_NO_QUERY if query else "")
            + (_NO_FRAGMENT if fragment else ""))


def _url_in_text(url: str) -> str:
    """:func:`_without_parts` of a URL found inside a message. When it has a query or a
    fragment, the punctuation after it is kept rather than removed with them."""
    end = len(url)
    while end and url[end - 1] in _CLOSERS and not url.startswith("removed>", end - 8):
        end -= 1
    if "?" not in url[:end] and "#" not in url[:end]:
        return _without_parts(url)
    return _without_parts(url[:end]) + url[end:]


def _redacted(match: "re.Match") -> str:
    if match.group(1):
        return _url_in_text(match.group(1))
    return _NO_USER if match.group(2) else _NO_QUERY


def _clean(text: object, limit: int = 500) -> str:
    """:func:`one_line` of ``text`` with every URL made safe. The cut comes last: cut
    first, a password could lose the ``@`` that marks it."""
    return one_line(_IN_TEXT_RE.sub(_redacted, one_line(text, sys.maxsize)), limit)


def _cause_of(exc: BaseException) -> str:
    """What an ``unreachable`` outcome of the default transport says of the standard
    library's exception: its class name, with ``errno`` and ``strerror`` of an OSError or a
    gaierror, or ``library``, ``reason`` and ``verify_message`` of an SSLError. Never its
    message, a file name, or anything of another class (a bad status line is in the server's
    own bytes)."""
    name, module = type(exc).__name__, type(exc).__module__
    if not isinstance(exc, OSError) or module not in ("builtins", "socket", "ssl"):
        return name
    if module == "ssl":
        where = ": ".join(filter(None, (getattr(exc, "library", None), getattr(exc, "reason", None))))
        said = " ".join(filter(None, (f"[{where}]" if where else "",
                                      getattr(exc, "verify_message", None))))
    else:
        said = f"[Errno {exc.errno}] {exc.strerror}" if exc.errno is not None and exc.strerror else ""
    return f"{name}: {said}" if said else name


def _refusal_text(code: str, part: str, cause: str) -> str:
    return f"{code}: {cause} ({part})" if cause else f"{code}: {part}"


class TransportError(Exception):
    """A transport failure. ``code`` is one of :data:`TRANSPORT_CODES`; ``part``
    is one line naming the address or the limit; ``cause``, when the code is
    ``unreachable`` because of an exception, names that exception (:func:`_cause_of`).
    One that a custom transport raises keeps only its code and class name."""

    def __init__(self, code: str, part: object, cause: str = ""):
        self.code, self.part, self.cause = code, _clean(part), _clean(cause, 200)
        super().__init__(_refusal_text(code, self.part, self.cause))


_OWN = object()          # marks a TransportError whose texts this library built


def _failure(code: str, part: str, cause: str = "") -> TransportError:
    """A TransportError of this library's own, which a refusal may quote."""
    exc = TransportError(code, part, cause)
    exc._own = _OWN
    return exc


def _outcome(exc: Exception, url: str) -> "tuple[str, str, str]":
    """The code, part and cause of a refusal for what a transport raised. Only the texts of
    the library's own TransportError are kept; of anything else, the class name."""
    name = type(exc).__name__
    if not isinstance(exc, TransportError):
        return "unreachable", safe_url(url), name
    code = getattr(exc, "code", None)
    # the library's own string, never the transport's object, which may only equal one
    code = next((c for c in TRANSPORT_CODES if str.__eq__(c, code) is True), "unreachable")
    if getattr(exc, "_own", None) is _OWN:
        return code, exc.part, exc.cause
    named = getattr(exc, "cause", "") or type(exc) is not TransportError
    return code, safe_url(url), name if named else ""


class ListUnreadable(PluginContractRefusal):
    """A list could not be read: a TransportError code, or ``not-json``,
    ``bad-shape``, ``list-version``. ``str()`` is ``<code>: <part at fault>``, or
    ``<code>: <cause> (<part at fault>)`` when the TransportError had a cause."""

    def __init__(self, code: str, part: object, cause: str = ""):
        self.code, self.part, self.cause = code, _clean(part), _clean(cause, 200)
        super().__init__(_refusal_text(code, self.part, self.cause))


def page_text(exc: ListUnreadable, source: "ListSource") -> str:
    """What the page's one line says of an unreadable list: ``str(exc)``, or, with a
    cause, the code, the cause and the host. The cause is cut to make room in a line of
    200 characters; the host is never cut, so a very long one makes the line longer."""
    if not exc.cause:
        return str(exc)
    url = exc.part if exc.part.startswith("https://") else safe_url(source.address)
    found = re.match(r"https://(\[[^\]]*\]|[^/?#:\s]*)", url.replace(_NO_USER, ""))
    head, tail = f"{exc.code}: ", f" ({found.group(1) if found else url})"
    room = 200 - len(f'The list "{source.name}" could not be read: {head}{tail}')
    cause = exc.cause if len(exc.cause) <= room else _cut(exc.cause, max(room - 3, 0)) + "..."
    return head + cause + tail


class FetchRefused(PluginContractRefusal):
    """``fetch`` refused: ``not-runnable`` (``reasons`` says why), ``artifact-host``,
    ``sha-mismatch``, ``manifest-mismatch``, ``not-a-wheel``, or a TransportError code."""

    def __init__(self, code: str, part: object, reasons: "tuple[Reason, ...]" = (),
                 cause: str = ""):
        self.code, self.part, self.reasons = code, _clean(part), tuple(reasons)
        self.cause = _clean(cause, 200)
        super().__init__(_refusal_text(code, self.part, self.cause))


class SourcesRefused(PluginContractRefusal):
    """The set of list sources is empty or invalid (code ``bad-sources``)."""

    code = "bad-sources"

    def __init__(self, part: object):
        self.part = _clean(part)
        super().__init__(f"bad-sources: {self.part}")


# --------------------------------------------------------------------------- #
# Shapes
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ListSource:
    """One named list: ``name`` (1 to 40 characters, one line, unique among the
    sources) and ``address`` (an ``https://`` address with a host). Checked by
    :func:`check_sources`, not by the constructor."""

    name: str
    address: str


@dataclass(frozen=True)
class ParsedList:
    """One source's file, read and parsed once: the raw items, in file order."""

    source: ListSource
    items: tuple


@dataclass(frozen=True)
class Entry:
    """A list entry. The constructor validates nothing (marking does)."""

    domain: str
    name: str
    description: str
    repository: str
    version: str
    artifact_url: str
    sha256: str
    contract: str
    hosts: tuple
    requirements: tuple
    requires_python: Optional[str] = None
    platforms: Optional[tuple] = None


@dataclass(frozen=True)
class Reason:
    code: str
    text: str


def _interpreter_platform() -> str:
    p = sys.platform
    if p.startswith("linux"):
        return "linux"
    if p == "darwin":
        return "macos"
    return "windows" if p in ("win32", "cygwin") else p


def _interpreter_python() -> "tuple[int, int]":
    return (sys.version_info[0], sys.version_info[1])


@dataclass(frozen=True)
class HostEnvironment:
    """What an entry is checked against: the interpreter's by default."""

    python: "tuple[int, int]" = field(default_factory=_interpreter_python)
    platform: str = field(default_factory=_interpreter_platform)


@dataclass(frozen=True)
class Availability:
    source: str
    entry: Optional[Entry]
    label: str
    status: str
    reasons: "tuple[Reason, ...]" = ()
    installed_version: Optional[str] = None


@dataclass(frozen=True)
class SourceResult:
    """Exactly one of ``entries`` (the tuple of Availability) and ``error``."""

    source: ListSource
    entries: "Optional[tuple[Availability, ...]]" = None
    error: Optional[ListUnreadable] = None


# --------------------------------------------------------------------------- #
# Addresses and sources
# --------------------------------------------------------------------------- #
def https_problem(url: object) -> bool:
    """True iff ``url`` is not an ``https`` address with a host and without user
    information, white space or a control character."""
    if not isinstance(url, str) or not plain_line(url) or any(ch.isspace() for ch in url):
        return True
    try:
        u = urlsplit(url)
        u.port                          # an invalid port raises
    except ValueError:
        return True
    return u.scheme != "https" or not u.hostname or "@" in u.netloc


def _source_problem(source: object, n: int) -> "str | None":
    """The fault of the ``n``th source, which is named by its number: a name is free text."""
    if not isinstance(source, ListSource):
        return f"source {n} is a {type(source).__name__}, not a ListSource"
    name = source.name
    if not isinstance(name, str) or not 1 <= len(name) <= 40 or not plain_line(name):
        return f"the name of source {n} is not 1 to 40 characters on one line"
    if https_problem(source.address):
        return f"the address of source {n} is not an https address with a host"
    return None


def check_sources(sources: object) -> "tuple[ListSource, ...]":
    """The sources, checked: a non-empty tuple of ListSource with valid, unique
    names and https addresses. Raises :class:`SourcesRefused` naming the fault."""
    if not isinstance(sources, tuple) or not sources:
        raise SourcesRefused("the sources are not a non-empty tuple of ListSource") from None
    seen: "set[str]" = set()
    for n, source in enumerate(sources, 1):
        problem = _source_problem(source, n)
        if problem is not None:
            raise SourcesRefused(problem) from None
        if source.name in seen:
            raise SourcesRefused(f"the name of source {n} is used twice") from None
        seen.add(source.name)
    # both are shown: the values themselves, never what the host's own str subclass makes of them
    return tuple(ListSource(str.__str__(s.name), str.__str__(s.address)) for s in sources)


# --------------------------------------------------------------------------- #
# The transport
# --------------------------------------------------------------------------- #
def _deadline_clock():
    """The clock and the timer of every :class:`_Deadline`: ``time.monotonic`` and
    ``threading.Timer``, looked up when the deadline is made. The deadline's end, the timer
    that cuts its sockets and the time left handed to each socket's timeout all come from
    this pair, so a test that replaces this one function drives all three from one fake
    clock. Not public API."""
    return time.monotonic, threading.Timer


class _Deadline:
    """ONE wall-clock deadline for a whole transport call, redirects included. At the
    deadline a timer shuts down every socket of the call, so it binds the TLS handshake,
    the headers and the body alike, whatever read is waiting (a server that drips one
    byte at a time never lets a single read time out); each connect attempt is given only
    the time left (:meth:`connect`). Name resolution is the one step it cannot cut."""

    def __init__(self, seconds: float):
        self._clock, timer = _deadline_clock()
        self.end, self.fired, self._socks = self._clock() + seconds, False, []
        self._guard = threading.Lock()
        self._timer = timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def left(self, url: str) -> float:
        left = self.end - self._clock()
        if self.fired or left <= 0:
            raise _failure("timeout", f"no answer in time from {safe_url(url)}")
        return left

    def connect(self, address, _timeout, source_address=None):
        """``HTTPSConnection._create_connection``: the TCP socket. The name is resolved
        once (outside the deadline), then its addresses are tried in turn, each given only
        the time left of the call: a shutdown does not end a connect in progress, and
        ``socket.create_connection`` would give every address the full time. The socket
        is watched through a duplicate (a shutdown of either reaches it under TLS)."""
        error: OSError = OSError(f"no address for {address[0]}")
        for family, kind, proto, _, addr in socket.getaddrinfo(*address, 0, socket.SOCK_STREAM):
            left = self.end - self._clock()
            if self.fired or left <= 0:
                raise TimeoutError
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(left)
                if source_address:
                    sock.bind(source_address)
                sock.connect(addr)
            except OSError as exc:
                if sock is not None:
                    sock.close()
                error = exc
                continue
            with self._guard:
                self._socks.append(sock.dup())
            if self.fired:
                self._fire()
            return sock
        raise error

    def _fire(self) -> None:
        with self._guard:
            self.fired = True
            for sock in self._socks:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self) -> None:
        self._timer.cancel()
        with self._guard:
            for sock in self._socks:
                sock.close()
            self._socks.clear()


def https_transport(*, ssl_context=None) -> Callable:
    """The default transport: GET over https with the platform's certificate
    verification (``ssl_context`` is for a test that trusts its own CA; Python's
    ``ssl`` defaults honour ``SSL_CERT_FILE`` and ``SSL_CERT_DIR``). Every address,
    each redirect included, must be https; at most ``max_redirects`` redirects; the
    whole call ends within ``timeout_s`` (:class:`_Deadline`), except name resolution,
    which the system resolver bounds and the deadline does not; at most ``max_bytes``
    reach ``sink``. No proxy, netrc, cookie or credential is used. Returns the final
    address."""
    import ssl
    ctx = ssl_context if ssl_context is not None else ssl.create_default_context()

    def transport(url: str, *, sink, max_bytes: int, timeout_s: float, max_redirects: int) -> str:
        deadline = _Deadline(timeout_s)
        try:
            for _ in range(max_redirects + 1):
                nxt = _one_request(ctx, url, sink, max_bytes, deadline)
                if nxt is None:
                    return url
                url = nxt
        finally:
            deadline.close()
        raise _failure("redirect-limit", f"more than {max_redirects} redirects, the last to {safe_url(url)}")
    return transport


def _one_request(ctx, url: str, sink: Callable, max_bytes: int, deadline: _Deadline) -> "str | None":
    """One GET. Returns the next address of a redirect, or None when the body
    reached the sink."""
    if https_problem(url):
        raise _failure("not-https", safe_url(url))
    u = urlsplit(url)
    conn = HTTPSConnection(u.hostname, u.port or 443, timeout=deadline.left(url), context=ctx)
    conn._create_connection = deadline.connect
    try:
        conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers=_HEADERS)
        resp = conn.getresponse()
        nxt, total = _answer(resp, url, max_bytes), 0
        while nxt is None and (chunk := resp.read(65536)):
            total += len(chunk)
            if total > max_bytes:
                raise _failure("too-large", f"more than {max_bytes} bytes from {safe_url(url)}")
            sink(chunk)
        deadline.left(url)          # a body cut at the deadline is never taken as whole
        # bytes still owed: http.client's read() ends a body the server cut, without an error
        if nxt is None and resp.length:
            raise _failure("unreachable", f"{safe_url(url)} ended before its Content-Length")
        return nxt
    except TransportError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if deadline.fired or isinstance(exc, TimeoutError):
            raise _failure("timeout", f"no answer in time from {safe_url(url)}") from None
        raise _failure("unreachable", safe_url(url), cause=_cause_of(exc)) from None
    finally:
        conn.close()


def _answer(resp, url: str, max_bytes: int) -> "str | None":
    """The next address of a redirect (checked before any connection to it), or None
    for a 200 whose body may be read; any other answer is refused."""
    if resp.status in _REDIRECTS:
        location = resp.getheader("Location")
        if not location:
            raise _failure("http-status", f"{resp.status} without a Location from {safe_url(url)}")
        nxt = urljoin(url, location.strip())
        if https_problem(nxt):
            raise _failure("not-https", safe_url(nxt))    # refused before any connection to it
        return nxt
    if resp.status != 200:
        raise _failure("http-status", f"{resp.status} from {safe_url(url)}")
    encoding = (resp.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding != "identity":
        raise _failure("http-status", f"a Content-Encoding other than identity from {safe_url(url)}")
    length = (resp.getheader("Content-Length") or "").strip()
    if length.isdigit() and int(length) > max_bytes:
        raise _failure("too-large", f"more than {max_bytes} bytes from {safe_url(url)}")
    return None


def _bounded(sink: Callable, limit: int) -> Callable:
    """``sink``, refusing once more than ``limit`` bytes came (whatever the transport)."""
    count = [0]

    def put(chunk) -> None:
        count[0] += len(chunk)
        if count[0] > limit:
            raise _failure("too-large", f"more than {limit} bytes")
        sink(bytes(chunk))
    return put


def _transfer(transport: Callable, url: str, sink: Callable, kind: str) -> str:
    """Run the transport for a list (``kind`` "list") or an artifact, turning
    any failure into ListUnreadable or FetchRefused with the same code."""
    if kind == "list":
        most, secs, refusal = MAX_LIST_BYTES, LIST_TIMEOUT_S, ListUnreadable
    else:
        most, secs, refusal = MAX_ARTIFACT_BYTES, FETCH_TIMEOUT_S, FetchRefused
    try:
        return transport(url, sink=_bounded(sink, most), max_bytes=most, timeout_s=secs,
                         max_redirects=MAX_REDIRECTS)
    except Exception as exc:            # noqa: BLE001 - any failure of the transport
        failed, part, cause = _outcome(exc, url)
    if cause:       # the host's name only: a path or a query may hold a signature
        host = _NO_ADDRESS if safe_url(url) == _NO_ADDRESS else urlsplit(str.__str__(url)).hostname
        logger.warning("plug-in %s from %s: %s: %s", kind, host, failed, _clean(cause, 200))
    raise refusal(failed, part, cause=cause) from None     # outside the handler: nothing chained


# --------------------------------------------------------------------------- #
# Reading a list
# --------------------------------------------------------------------------- #
def read_list(source: ListSource, *, transport: "Callable | None" = None) -> ParsedList:
    """Read and parse one source's file once. Raises :class:`ListUnreadable`."""
    address = getattr(source, "address", None)
    if https_problem(address):
        raise ListUnreadable("not-https", _address(safe_url(address))) from None
    buf = bytearray()
    _transfer(transport or https_transport(), address, buf.extend, "list")
    return ParsedList(source, _parse_list(bytes(buf)))


def _strict_json(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None:    # outside the handler: the error, which holds the list, is not chained
        raise ListUnreadable("not-json", "the list is not UTF-8") from None
    if _nesting_depth_exceeds(text, MAX_NESTING_DEPTH):
        raise ListUnreadable("not-json", f"the list nests deeper than {MAX_NESTING_DEPTH} levels")
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys,
                          parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError) as exc:
        failed = type(exc).__name__     # the message may quote the list: the class only
    raise ListUnreadable("not-json", f"the list does not parse as JSON ({failed})") from None


def _unknown_keys(keys: list) -> str:
    """The unknown keys of a list's top level: one that is a plain word is named, as a
    field's name; any other is free text of the list and is only counted."""
    named = [_short(k) for k in keys if _KEY_RE.fullmatch(k)][:5]
    if not named:
        return f"{len(keys)} unknown key(s) beside list_version and plugins"
    others = len(keys) - len(named)
    return "unknown key " + ", ".join(named) + (f" and {others} other(s)" if others else "")


def _parse_list(raw: bytes) -> tuple:
    data = _strict_json(raw)
    if not isinstance(data, dict):
        raise ListUnreadable("bad-shape", f"the top level is {type(data).__name__}, not an object") from None
    version = data.get("list_version", 1)
    if type(version) is not int or version != 1:
        said = _short(version) if type(version) is int else f"a {type(version).__name__}"
        raise ListUnreadable("list-version",
                             f"the list is version {said}, this library reads version 1") from None
    extra = [k for k in data if k not in ("list_version", "plugins")]
    if extra:
        raise ListUnreadable("bad-shape", _unknown_keys(extra)) from None
    missing = [k for k in ("list_version", "plugins") if k not in data]
    if missing:
        raise ListUnreadable("bad-shape", "missing key " + ", ".join(missing)) from None
    if not isinstance(data["plugins"], list):
        raise ListUnreadable("bad-shape", "plugins is not an array") from None
    if len(data["plugins"]) > MAX_ENTRIES:
        raise ListUnreadable("too-large",
                             f"{len(data['plugins'])} entries, at most {MAX_ENTRIES}") from None
    return tuple(data["plugins"])


# --------------------------------------------------------------------------- #
# Checking and marking entries
# --------------------------------------------------------------------------- #
_REQUIRED = ("domain", "name", "description", "repository", "version", "artifact_url",
             "sha256", "contract", "hosts", "requirements")
_OPTIONAL = ("requires_python", "platforms")
FIELDS = _REQUIRED + _OPTIONAL


def _text(value: object, most: int) -> "str | None":
    if isinstance(value, str) and not writable(value):
        return "a character cannot be written as UTF-8 (a lone surrogate)"
    if not isinstance(value, str) or not 1 <= len(value) <= most or not plain_line(value):
        return f"expected 1 to {most} characters on one line, no control character"
    return None


def _repository(value: object) -> bool:
    m = _REPO_RE.fullmatch(value) if isinstance(value, str) else None
    return m is not None and not {m.group(1), m.group(2)} & {".", ".."}


def artifact_problem(url: object, repository: object) -> "str | None":
    """Why ``url`` is not a GitHub release asset of ``repository`` (None when it is)."""
    if not _repository(repository):
        return "the repository is not owner/name"
    m = _ARTIFACT_RE.fullmatch(url) if isinstance(url, str) and len(url) <= 2048 else None
    if m is None or {m.group(2), m.group(3)} & {".", ".."}:
        return ("expected https://github.com/<repository>/releases/download/<tag>/<file>, "
                "for example https://github.com/owner/name/releases/download/v1.0.0/x.whl")
    if m.group(1).lower() != repository.lower():
        return "the release is not of this entry's repository"
    return None


def _names(value: object, most: int, rule: Callable[[object], bool]) -> bool:
    return (isinstance(value, list) and 1 <= len(value) <= most
            and len(set(map(str, value))) == len(value) and all(rule(v) for v in value))


def _requirements(value: object) -> "str | None":
    if isinstance(value, list) and not all(writable(v) for v in value if isinstance(v, str)):
        return "a character of a text cannot be written as UTF-8 (a lone surrogate)"
    if isinstance(value, list) and len(value) <= 16 and all(_text(v, 200) is None for v in value):
        return None
    return "expected at most 16 texts of 1 to 200 characters"


_CHECKS: "dict[str, Callable[[object, dict], str | None]]" = {
    "domain": lambda v, _: None if matches("domain", v) else "expected a domain such as spec_review",
    "name": lambda v, _: _text(v, 80),
    "description": lambda v, _: _text(v, 200),
    "repository": lambda v, _: None if _repository(v) else
    "expected owner/name, for example example-owner/example-plugins",
    "version": lambda v, _: None if matches("version", v) else "expected a version such as 1.0.0",
    "artifact_url": lambda v, item: artifact_problem(v, item.get("repository")),
    "sha256": lambda v, _: None if isinstance(v, str) and _SHA_RE.fullmatch(v) else
    f"expected 64 lower-case hex characters, for example {_SHA_EXAMPLE}",
    "contract": lambda v, _: None if isinstance(v, str) and _CONTRACT_RE.fullmatch(v) else
    'expected "MAJOR.MINOR", each a number of at most 9 digits, for example 0.6',
    "hosts": lambda v, _: None if _names(v, 8, lambda h: matches("host_name", h)) else
    'expected 1 to 8 different host names, for example ["gnomon"]',
    "requirements": lambda v, _: _requirements(v),
    "requires_python": lambda v, _: None if isinstance(v, str) and _PYTHON_RE.fullmatch(v) else
    "expected >=MAJOR.MINOR, each a number of at most 9 digits, for example >=3.10",
    "platforms": lambda v, _: None if _names(v, 3, lambda p: p in PLATFORMS) else
    'expected 1 to 3 different of linux, macos, windows, for example ["linux"]',
}


def reason(code: str, text: object) -> Reason:
    return Reason(code, one_line(text, 200))


def _plain_word(value: object) -> bool:
    """True iff a page reason may quote ``value``, which is free text of the list: the same
    rule as for an unknown key at the top level (:func:`_unknown_keys`)."""
    return type(value) is str and _KEY_RE.fullmatch(value) is not None


def _unknown_field(key: object) -> Reason:
    said = _short(key) if _plain_word(key) else "a key (name withheld)"
    return reason("unknown-field", f"{said} is not a field of a list entry")


def _duplicate(domain: str) -> Reason:
    if _plain_word(domain):
        return reason("duplicate", f"{domain} is the domain of more than one entry")
    return reason("duplicate", "the domain (value withheld) is that of more than one entry")


def entry_reasons(item: dict) -> "list[Reason]":
    """Every fault of one entry object against IF-PLIST-ENTRY, in field order."""
    out = [_unknown_field(k) for k in item if k not in FIELDS]
    for name in FIELDS:
        if name not in item:
            if name in _REQUIRED:
                out.append(reason("missing-field", f"{name} is missing"))
            continue
        problem = _CHECKS[name](item[name], item)
        if problem is not None:
            out.append(reason("bad-field", f"{name}: {problem}"))
    return out


def entry_of(item: dict) -> Entry:
    """The Entry of a valid entry object."""
    platforms = item.get("platforms")
    return Entry(item["domain"], item["name"], item["description"], item["repository"],
                 item["version"], item["artifact_url"], item["sha256"], item["contract"],
                 tuple(item["hosts"]), tuple(item["requirements"]), item.get("requires_python"),
                 tuple(platforms) if platforms is not None else None)


def _python_fails(requires: object, env: HostEnvironment) -> bool:
    if requires is None:
        return False
    m = _PYTHON_RE.fullmatch(requires) if isinstance(requires, str) else None
    return m is None or tuple(env.python)[:2] < (int(m.group(1)), int(m.group(2)))


def _shown(value: object, known: object) -> str:
    """``value`` when it is a plain string of the form of its field, else a placeholder: a
    refusal quotes no free text of an entry (a hand-made Entry is not checked)."""
    return value if type(value) is str and known else "(not shown)"


def _not_a_sequence(name: str) -> Reason:
    """The fault of a hand-made Entry's ``hosts`` or ``platforms`` that is no tuple or list: a
    string there would be read, and shown, one character at a time."""
    return reason("bad-field", f"{name}: {_CHECKS[name](None, {})}")


def runnable_reasons(entry: Entry, environment: "HostEnvironment | None",
                     host_name: str) -> "list[Reason]":
    """The five checks, in order; every failure is reported."""
    env = environment or HostEnvironment()
    out = []
    try:
        check_contract(entry.contract)
    except ContractVersionRefused:
        wanted = entry.contract
        said = _shown(wanted, isinstance(wanted, str) and _CONTRACT_RE.fullmatch(wanted))
        out.append(reason("contract", f"written for contract {said}; "
                                      f"this host implements {HOST_CONTRACT}"))
    if _python_fails(entry.requires_python, env):
        wanted = entry.requires_python
        said = _shown(wanted, isinstance(wanted, str) and _PYTHON_RE.fullmatch(wanted))
        out.append(reason("python", f"needs Python {said}, this host runs "
                                    f"{env.python[0]}.{env.python[1]}"))
    if entry.platforms is not None and not isinstance(entry.platforms, (tuple, list)):
        out.append(_not_a_sequence("platforms"))
    elif entry.platforms is not None and env.platform not in entry.platforms:
        said = ", ".join(_shown(p, p in PLATFORMS) for p in entry.platforms)
        out.append(reason("platform", f"runs on {said}; this host is {env.platform}"))
    if not isinstance(entry.hosts, (tuple, list)):
        out.append(_not_a_sequence("hosts"))
    elif host_name not in entry.hosts:
        said = ", ".join(_shown(h, matches("host_name", h)) for h in entry.hosts)
        out.append(reason("host", f"written for {said}; this host is {host_name}"))
    if entry.requirements:
        out.append(reason("requirements", f"needs {len(entry.requirements)} requirement(s); "
                                          "requirements are not installed in contract v0.1"))
    return out


@dataclass(frozen=True)
class _Marking:
    source: str
    duplicates: frozenset
    environment: Optional[HostEnvironment]
    host_name: str
    installed_of: Callable[[str], Optional[str]]


def _duplicates(items: tuple) -> frozenset:
    seen: "set[str]" = set()
    twice: "set[str]" = set()
    for item in items:
        d = item.get("domain") if isinstance(item, dict) else None
        if isinstance(d, str):
            (twice if d in seen else seen).add(d)
    return frozenset(twice)


def _mark_one(ctx: _Marking, n: int, item: object) -> Availability:
    label = f"entry {n}"
    if not isinstance(item, dict):
        return Availability(ctx.source, None, label, "invalid",
                            (reason("bad-field", f"{label} is not an object"),))
    reasons = entry_reasons(item)
    domain = item.get("domain")
    if matches("domain", domain):
        label = domain
    if isinstance(domain, str) and domain in ctx.duplicates:
        reasons.append(_duplicate(domain))
    if reasons:
        return Availability(ctx.source, None, label, "invalid", tuple(reasons))
    entry = entry_of(item)
    blocked = runnable_reasons(entry, ctx.environment, ctx.host_name)
    return Availability(ctx.source, entry, label, "blocked" if blocked else "runnable",
                        tuple(blocked), ctx.installed_of(entry.domain))


def mark_items(parsed: ParsedList, environment: "HostEnvironment | None", host_name: str,
               installed_of: Callable[[str], Optional[str]]) -> "tuple[Availability, ...]":
    """One Availability per item of ``parsed``, in file order."""
    ctx = _Marking(parsed.source.name, _duplicates(parsed.items), environment, host_name,
                   installed_of)
    return tuple(_mark_one(ctx, n, item) for n, item in enumerate(parsed.items, 1))


def available(sources: "tuple[ListSource, ...]", *, environment: "HostEnvironment | None",
              transport: "Callable | None", host_name: str,
              installed_of: Callable[[str], Optional[str]]) -> "tuple[SourceResult, ...]":
    """One SourceResult per source, in the order given; one failing never stops the others."""
    out = []
    for source in check_sources(sources):
        try:
            parsed = read_list(source, transport=transport)
        except ListUnreadable as exc:
            out.append(SourceResult(source, error=exc))
            continue
        out.append(SourceResult(source, entries=mark_items(parsed, environment, host_name,
                                                           installed_of)))
    return tuple(out)


# --------------------------------------------------------------------------- #
# Staging and fetch
# --------------------------------------------------------------------------- #
def downloads_dir(state_root: "str | os.PathLike[str]") -> Path:
    return Path(os.path.abspath(state_root)) / "downloads"


def _unlink_quiet(path: "str | os.PathLike[str]") -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def clean_staging(folder: Path) -> None:
    """Remove each ``.part`` and ``<sha256>.whl`` older than STAGED_MAX_AGE_S;
    anything else in the folder is untouched."""
    oldest = now() - STAGED_MAX_AGE_S
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return
    for name in names:
        if not (name.endswith(".part") or _STAGED_RE.fullmatch(name)):
            continue
        try:
            st = os.lstat(folder / name)
            if stat.S_ISREG(st.st_mode) and st.st_mtime < oldest:
                os.unlink(folder / name)
        except OSError:
            pass


def discard_staged(state_root: "str | os.PathLike[str]", source: object) -> bool:
    """Delete ``source`` when it is a staged wheel (``<state_root>/downloads/<sha256>.whl``)."""
    if not isinstance(source, (str, os.PathLike)):
        return False
    path = Path(os.path.abspath(source))
    if path.parent != downloads_dir(state_root) or not _STAGED_RE.fullmatch(path.name):
        return False
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    return True


def _staging(state_root) -> Path:
    folder = downloads_dir(state_root)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    clean_staging(folder)
    return folder


def _download(entry: Entry, folder: Path, transport: Callable) -> Path:
    """Download to a ``.part`` file, hashing as it goes; rename it ``<sha256>.whl``
    only when the digest is the entry's."""
    fd, part = tempfile.mkstemp(dir=folder, suffix=".part")
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            def sink(chunk: bytes) -> None:
                digest.update(chunk)
                fh.write(chunk)
            _transfer(transport, entry.artifact_url, sink, "fetch")
        got = digest.hexdigest()
        if got != entry.sha256:
            raise FetchRefused("sha-mismatch", f"expected {entry.sha256}, got {got}") from None
        final = folder / f"{entry.sha256}.whl"
        os.replace(part, final)
        return final
    except BaseException:
        _unlink_quiet(part)
        raise


def _has_form(name: str, value: object) -> bool:
    if name == "contract":
        return isinstance(value, str) and _CONTRACT_RE.fullmatch(value) is not None
    return matches(name, value)


def _check_wheel(entry: Entry, path: Path) -> None:
    try:
        data, read = read_manifest(path).data, True     # executes nothing of the package
    except Exception:                   # noqa: BLE001 - any unreadable wheel
        read = False
    if not read:
        _unlink_quiet(path)
        raise FetchRefused("not-a-wheel", f"{path.name} is not a readable wheel") from None
    for name in ("domain", "version", "contract"):
        got = data.get(name) if isinstance(data, dict) else None
        want = getattr(entry, name)
        if got != want:
            _unlink_quiet(path)
            said = _short(got) if got is None or _has_form(name, got) else "(not shown)"
            raise FetchRefused("manifest-mismatch", f"{name}: the entry says "
                               f"{_shown(want, _has_form(name, want))}, "
                               f"the wheel's manifest says {said}") from None


def fetch_entry(entry: "Entry | Availability", state_root, host_name: str,
                environment: "HostEnvironment | None", transport: "Callable | None") -> Path:
    """REQ-PLIST-FETCH: the Path of a staged, verified wheel, or FetchRefused."""
    if isinstance(entry, Availability):
        entry = entry.entry
    if not isinstance(entry, Entry):
        raise FetchRefused("not-runnable", "the entry is not valid") from None
    blocked = runnable_reasons(entry, environment, host_name)
    if blocked:
        raise FetchRefused("not-runnable", "; ".join(f"{r.code}: {r.text}" for r in blocked),
                           tuple(blocked)) from None
    problem = artifact_problem(entry.artifact_url, entry.repository)
    if problem is not None:
        raise FetchRefused("artifact-host", f"{_address(safe_url(entry.artifact_url))}: {problem}") from None
    if not (isinstance(entry.sha256, str) and _SHA_RE.fullmatch(entry.sha256)):
        raise FetchRefused("sha-mismatch", "the entry's sha256 is not 64 lower-case hex characters") from None
    # it names the staged file and is shown: the value itself
    entry = replace(entry, sha256=str.__str__(entry.sha256))
    path = _download(entry, _staging(state_root), transport or https_transport())
    _check_wheel(entry, path)
    return path
