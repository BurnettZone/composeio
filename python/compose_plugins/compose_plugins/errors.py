"""Refusals: every refusal in this library is loud and names what it refuses.

[SPEC:CXC-PLUGIN-CONTRACT] says each refusal at install names the field
([CXC-PC-MANIFEST-FIELDS] boundary-case) and that "loudly" means a named,
human-readable reason ([CXC-PC-NEGATIVE-CONTROLS]). So no refusal here is a
bare ``ValueError``: each one carries the field path (or the source, or both
digests) as data, and its text says the same thing for a human.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


class PluginContractRefusal(Exception):
    """Base class of every refusal this library raises."""


@dataclass(frozen=True)
class Refusal:
    """One refused field. ``field`` is a path such as ``domain``,
    ``requirements[2]`` or ``bus.publishes[0].type``."""

    field: str
    message: str

    def __str__(self) -> str:
        return f"{self.field}: {self.message}"


class ManifestRefused(PluginContractRefusal):
    """The manifest failed validation. ``refusals`` lists every refused field."""

    def __init__(self, refusals: "list[Refusal]"):
        if not refusals:
            raise ValueError("ManifestRefused needs at least one Refusal")
        self.refusals = list(refusals)
        lines = "\n".join(f"  - {r}" for r in self.refusals)
        super().__init__(f"manifest REFUSED ({len(self.refusals)} field(s)):\n{lines}")

    @property
    def fields(self) -> "list[str]":
        return [r.field for r in self.refusals]


class ContractVersionRefused(PluginContractRefusal):
    """The manifest's ``contract`` cannot be accepted by this host
    ([CXC-PC-VERSION-RULE]). Carries both versions (``manifest`` may be the
    raw, malformed value)."""

    def __init__(self, message: str, *, manifest: object, host: str):
        self.manifest = manifest
        self.host = host
        super().__init__(message)


class PackageSourceRefused(PluginContractRefusal):
    """The package source is not a kind v0.1 accepts, or cannot be read
    ([CXC-PC-LIFECYCLE-INSTALL] package-sources). ``kind`` names the source
    kind (for example ``git URL``)."""

    def __init__(self, message: str, *, source: str, kind: str):
        self.source = source
        self.kind = kind
        super().__init__(message)


class ManifestUnreadable(PluginContractRefusal):
    """``manifest.json`` is missing, not UTF-8, or not valid JSON
    ([CXC-PC-MANIFEST-FILE] boundary-case). ``path`` names the failing path."""

    def __init__(self, message: str, *, path: str):
        self.path = path
        super().__init__(message)


class ManifestShaMismatch(PluginContractRefusal):
    """The fetched manifest is not the one shown at consent
    ([CXC-PC-NC-TAMPERED-MANIFEST]). Carries both digests."""

    def __init__(self, *, expected: str, actual: str, location: str):
        self.expected = expected
        self.actual = actual
        self.location = location
        super().__init__(
            f"install REFUSED: manifest_sha256 mismatch for {location}: "
            f"expected (consented) {expected}, actual (fetched) {actual}")


class HostNameRefused(PluginContractRefusal):
    """A host's OWN name breaks [CXC-PC-HOST-SECTIONS] host-name-rule (r10):
    it must match ^[a-z][a-z0-9_]*$ and is never ``bus``, ``code`` or
    ``permission`` (``permission`` since r21, with the permission grant forms)."""

    def __init__(self, name: object):
        self.name = name
        super().__init__(f"host name {name!r} REFUSED: a host name matches "
                         f"^[a-z][a-z0-9_]*$ and is never 'bus', 'code' or "
                         f"'permission' (the prefixes of the built-in grant forms)")


class ConsentRefused(PluginContractRefusal):
    """A consent-layer input is malformed (for example a host grant without
    its ``<host>:`` prefix, or an isolation level below the plug-in's floor)."""


# --------------------------------------------------------------------------- #
# Contract 0.2 ([DELTA:CXC-PLUGIN-CONTRACT-V0-2-DELTA]).
# --------------------------------------------------------------------------- #
class EulaShaMismatch(PluginContractRefusal):
    """The EULA file is not the one shown at consent, or the caller's
    ``consented_eula_sha256`` is missing, malformed or given for a manifest
    without ``eula`` ([CXC-PC-V02-EULA-HASH-RECORD] bound-to-the-shown-text).
    Carries both digests (``expected`` is what the caller consented to)."""

    def __init__(self, message: str, *, expected: object, actual: "str | None"):
        self.expected = expected
        self.actual = actual
        super().__init__(message)


class ConfigRefused(PluginContractRefusal, ValueError):
    """``configure`` was given a config that the plug-in's schema refuses
    ([CXC-PC-LIFECYCLE-CONFIG] configure-rule). Raised before any write: nothing
    is logged or stored. ``reasons`` are the ``config:<field>: <message>`` texts
    that a start would park with."""

    def __init__(self, domain: str, reasons: "list[str]"):
        self.domain = domain
        self.reasons = list(reasons)
        super().__init__(f"configure REFUSED for {domain!r}: {'; '.join(self.reasons)}")


class PromptNotPrepared(PluginContractRefusal):
    """``record_decline`` was given a prompt this manager did not prepare
    ([CXC-PC-V02-RECORD-DECLINE-PROMPT-VALIDITY] prepared)."""

    def __init__(self) -> None:
        super().__init__("record_decline REFUSED: the prompt was not prepared by this manager")


class PromptStale(PluginContractRefusal):
    """``record_decline`` was given a prompt whose subject changed since it was
    prepared, or that was already declined ([CXC-PC-V02-RECORD-DECLINE-PROMPT-VALIDITY])."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"record_decline REFUSED: the prompt is stale: {reason}")


_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: the token recorded for a class whose name is not an identifier (candidate
#: review A1, ruled: type("x y", (Exception,), {}) makes one)
NON_IDENTIFIER_CLASS = "NonIdentifierException"


def safe_class_name(exc: BaseException) -> str:
    """The exception's class name for install-log text
    ([CXC-PC-V02-INSTALL-LOG-FAILURE-TEXT]): ``type(exc).__name__`` when it is an
    identifier (cut to 200 characters), else ``NonIdentifierException``, so
    no other text of the class can reach the log, a finding or a message,
    and an abort event can always be written."""
    name = type(exc).__name__
    if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
        return NON_IDENTIFIER_CLASS
    return name[:200]


class InstallLogRefused(PluginContractRefusal):
    """An event could not be appended to ``installs.jsonl``
    ([CXC-PC-V02-INSTALL-LOG-WRITE-ORDER] failure-of-the-append). The message
    names the log path and the CLASS of the underlying error, never its text
    ([CXC-PC-V02-INSTALL-LOG-FAILURE-TEXT])."""

    def __init__(self, path: object, error_class: str):
        self.path = str(path)
        self.error_class = error_class
        super().__init__(f"install log REFUSED: an event could not be appended to "
                         f"{self.path} ({error_class}); nothing changed")


# --------------------------------------------------------------------------- #
# Contract 0.3 ([CXC-PC-V03-STORES-COMPAT] manager-signatures): new exceptions only.
# --------------------------------------------------------------------------- #
class ConsentDenied(PluginContractRefusal):
    """The host's gate refused (or, from 0.3, the operator refused an install); the
    refusal is recorded and nothing changed. Defined here so :class:`OperatorDeclined`
    can be one too; ``compose_plugins.lifecycle.ConsentDenied`` is this class."""


class OperatorDeclined(ConsentDenied):
    """An operator's refuse or cancel stopped an ``upgrade`` that needed no
    consent gate ([CXC-PC-V03-REFUSE-ALWAYS-STOPS]). Nothing changed; one
    ``decline`` lifecycle entry was written. Not a failure: the web manager
    answers it with a redirect."""


class PolicyRefused(PluginContractRefusal):
    """The host's ``policy`` hook refused an install or upgrade, or failed
    closed ([CXC-PC-V03-HOST-POLICY-HOOK] rules (4), (5)). ``text`` is the
    host's own refusal text, or None when the hook failed or returned a
    malformed policy (the message then names the exception CLASS or the
    offending warning id only)."""

    def __init__(self, message: str, *, text: "str | None" = None):
        self.text = text
        super().__init__(message)


class WarningAckRefused(PluginContractRefusal):
    """The ``acknowledged_warnings`` mapping does not match the warnings the
    operator was shown ([CXC-PC-V03-WARNING-ACK] rule (3)). ``key`` names the
    acknowledgement key (``<source>:<id>``) at fault. Raised before the gate,
    with nothing recorded and nothing placed."""

    def __init__(self, message: str, *, key: "str | None",
                 keys: "tuple[str, ...] | None" = None):
        self.key = key
        #: every acknowledgement key at fault (all the unticked warnings, not only the first)
        self.keys = tuple(keys) if keys is not None else ((key,) if key else ())
        super().__init__(message)


class DispatchThreadWaitRefused(PluginContractRefusal):
    """(0.7) A wait made on a request host's dispatch thread for an outcome that only that same
    thread can give: ``result()`` or ``exception()`` of a request's future that is not yet done,
    or an ``Asker.ask`` through a link of that host (from a ``may_ask`` hook, a done-callback, a
    subscriber, or plug-in or host code the thread runs, such as a plug-in's ``stop()`` inside a
    ``disable`` that a hook called). The thread would wait for itself and never move again, so the
    wait is refused at once: nothing was waited for, and an ask sent nothing. A request whose
    future was refused goes on and its future resolves once as ever (``add_done_callback`` sees
    it). ``host`` names the request host; ``what`` the wait. It is a sibling of
    ``DispatchThreadRefused`` (a lifecycle call on that thread while another thread holds the
    plug-in's lock), not that class: no lock and no other thread is involved, and it is raised by
    the request host, which needs no plug-in manager."""

    def __init__(self, host: str, what: str):
        self.host, self.what = host, what
        super().__init__(
            f"{what} REFUSED: this wait is on the dispatch thread of request host {host!r}, and "
            "only that thread can give the outcome it waits for, so it would never end; nothing "
            "was waited for; wait from another thread, or, instead of waiting, give a request's future "
            "a done-callback")
