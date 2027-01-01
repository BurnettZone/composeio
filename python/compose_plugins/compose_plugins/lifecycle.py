"""The lifecycle operations ([CXC-PC-LIFECYCLE-STATES] to -UNINSTALL).

States: ``available`` -> (consent) ``installed`` -> ``enabled`` <-> ``disabled``
-> ``uninstalled``. Upgrade runs from ``installed`` or ``enabled`` (never
``disabled``). Every other (operation, state) pair is refused naming both.
Inside ``enabled`` the plug-in's health is ``running``, ``parked(<reason>)``,
``degraded(<reason>)``, ``stopped`` or ``failed(<reason>)``.

Consent-before-code: ``prepare_install``/``prepare_upgrade`` read the manifest
WITHOUT executing anything and render the consent content; ``install`` /
``upgrade`` re-read the package, verify ``manifest_sha256`` against the digest
that was shown, and ask the HOST's consent gate. Only ``enable`` imports the
plug-in (in-process level) or a child does (subprocess level).

v0.1 limits that bind every host: a manifest whose ``requirements`` is not
``[]`` is refused at install (r15); nothing ever auto-upgrades
([CXC-PC-LIFECYCLE-UPGRADE] (3)).

Contract 0.2 ([DELTA:CXC-PLUGIN-CONTRACT-V0-2-DELTA]):

* a declared EULA is read at prepare time into ``ConsentContent.eula``;
  ``install``/``upgrade`` take ``consented_eula_sha256`` and refuse a EULA that
  changed after the screen; a changed EULA on upgrade asks the gate again
  ([CXC-PC-V02-EULA-HASH-RECORD], -EULA-RECONSENT);
* ``record_decline`` writes one refusal record for a prompt THIS manager
  prepared and that is still fresh, and nothing else
  ([CXC-PC-V02-RECORD-DECLINE] and its two neighbours);
* every write of ``installs.json`` is preceded by one ``installs.jsonl`` event
  (write-ahead), the record carries its ``event_seq``, and a failure after the
  append leaves an ``abort`` event ([CXC-PC-V02-INSTALL-LOG-WRITE-ORDER]);
  ``install_log_findings()`` reports what does not agree, and nothing is ever
  repaired or blocked because of it.

Contract 0.3 ([CXC-PC-V03-BASIS]):

* consent is asked at ``install`` and at an ``upgrade`` that widens, changes the
  EULA, or adds or changes a capability token or a warning
  ([CXC-PC-V03-CONSENT-TRIGGERS], [CXC-PC-V03-DECLARATION-CHANGE-PREDICATE]);
  ``enable``, ``disable``, ``configure`` and ``uninstall`` take no gate;
* a refuse always stops: an ``upgrade`` that needs no gate and is called with
  ``accepted=False`` raises :class:`OperatorDeclined` before any side effect
  ([CXC-PC-V03-REFUSE-ALWAYS-STOPS]);
* every state-changing operation, ``configure`` and a refusal included, appends one
  operator-attributed entry to ``installs.jsonl`` ([CXC-PC-V03-LIFECYCLE-RECORD]);
* the host's ``policy`` hook adds host warnings and may refuse; each warning is
  acknowledged on its own ([CXC-PC-V03-HOST-POLICY-HOOK], [CXC-PC-V03-WARNING-ACK]);
* ``uninstall(delete_data=True)`` removes the plug-in's data folder, and only that
  exact path, after a path-safety preflight ([CXC-PC-V03-UNINSTALL-DATA-CHOICE]).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import weakref
import zipfile
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import config_errors, not_json_reason
from .consent import (
    ConsentContent, ConsentEula, ConsentRecord, ConsentStore, consent_id,
    declarations_change, granted_set, make_record, render_consent, ui_changes, upgrade_widens,
    without_waking,
)
from . import plugin_list
from .derive import DriftRefused, check_drift, drift_from, resolve_entry
from .errors import (
    ConfigRefused, ConsentDenied, EulaShaMismatch, InstallLogRefused, ManifestRefused, OperatorDeclined,
    PluginContractRefusal,
    PolicyRefused, PromptNotPrepared, PromptStale, Refusal, WarningAckRefused,
    safe_class_name,
)
from .host import ConsentRequest, Host, HostPolicy, HostWarning, check_ui_exposure, policy_view
from .manifest import (ISOLATION_LEVELS, Manifest, matches, ui_port_arg_tokens,
                       validate_manifest, warning_problem)
from .version import parse_contract
from .errors import ManifestShaMismatch
from .package import ManifestFile, read_eula, read_manifest, verify_manifest_sha256
from .probe_client import run_probe
from .reqhost import HostLink, Peer, RequestHost, checked_verbs
from .requests import json_size
from .runner import (AUDIENCES_LIMIT, QUEUE_BYTES, UP, InprocessPlugin, StatusTeller,
                     SubprocessPlugin, check_limits, tell_through)
from .store import (
    ConfigStore, InstallLog, InstallLogFinding, InstallStore,
    install_log_findings as _install_log_findings, operator_problem,
)

logger = logging.getLogger(__name__)

STATES = ("available", "installed", "enabled", "disabled", "uninstalled")
ALLOWED: "dict[str, frozenset[str]]" = {
    "install": frozenset({"available", "uninstalled"}),
    "configure": frozenset({"installed", "enabled", "disabled"}),
    "enable": frozenset({"installed", "disabled"}),
    "disable": frozenset({"enabled"}),
    "upgrade": frozenset({"installed", "enabled"}),
    "uninstall": frozenset({"installed", "enabled", "disabled"}),
}
OPERATIONS = tuple(ALLOWED)

REQUIREMENTS_V01 = ("requirements are not installed in contract v0.1: installing a pin "
                    "also installs its transitive dependencies, which are code you never "
                    "consented to, and needs a package index; installing requirements "
                    "arrives in v0.2")


class TransitionRefused(PluginContractRefusal):
    def __init__(self, domain: str, state: str, operation: str):
        self.domain, self.state, self.operation = domain, state, operation
        allowed = sorted(ALLOWED.get(operation, ("enabled",)))   # resume is no operation
        super().__init__(f"{operation} REFUSED for {domain!r}: it is {state!r}; "
                         f"{operation} is allowed only from {allowed}")


class DispatchThreadRefused(PluginContractRefusal):
    """(0.7) A lifecycle call for ``domain`` made on the request host's dispatch thread (from a
    future's done-callback, a ``may_ask`` hook or a bus subscriber the host's publish runs) found
    the plug-in's lock held by another thread. That thread may be waiting for the dispatch thread
    (a disable ending the plug-in's requests, a wait for room in the full hand-off queue, or code
    the library calls under the lock: a host callback, a plug-in's ``start`` or ``stop``), so the
    dispatch thread never waits for it: the call is refused at once. The other call goes on and
    sets the state as it would have. Make the call from another thread.

    ``started`` is False when the refusal came before the call did anything: nothing changed.
    It is True for an ``enable``, ``resume`` or ``upgrade`` on the dispatch thread that had already
    started the plug-in and then could not take the lock again to stop the run whose first status
    the host did not take (``cause``, the hook's error or a TimeoutError): this call leaves that
    run as it is, does not stop it and records no ``failed`` status for it (the call that holds
    the lock may stop it); the text says so. (Its first
    lock was taken before anything was done, so an ordinary refusal changes nothing.)"""

    def __init__(self, domain: str, *, cause: "BaseException | None" = None,
                 status: "str | None" = None):
        self.domain, self.started, self.cause = domain, cause is not None, cause
        if cause is None:
            text = (f"REFUSED for {domain!r}: this call is on the host's dispatch thread, and "
                    "another thread holds this plug-in's lock (for example a disable ending its "
                    "requests); nothing changed; call it from another thread")
        else:
            text = (f"REFUSED for {domain!r} after its start: this call, on the host's dispatch "
                    "thread, started the plug-in, and the host did not take the status that says "
                    f"it is up ({type(cause).__name__}: {cause}); another thread holds this "
                    "plug-in's lock, so this call could not take it again to stop that run: this "
                    "call has NOT stopped it (the other thread's call may; its status when "
                    f"refused: {status!r}) and recorded no failed status; disable it from another "
                    "thread if it should not run")
        super().__init__(text)


class _DomainLock:
    """(0.7) The re-entrant lock of one plug-in name, which its operations hold for their whole run.
    Any thread but the request host's dispatch thread waits for it as for any held lock, and so
    never sees a half-done operation. The DISPATCH THREAD NEVER WAITS FOR IT: held by another
    thread, it is refused at once (:class:`DispatchThreadRefused`). The holder may wait for the
    dispatch thread (the library's own waits, and whatever a host callback or a plug-in's code
    run under the lock waits for), and a dispatch thread that waited back would never move again;
    refused, it goes on. This lock never waits for the dispatch thread itself; that only its
    holder can do, and no other lock of the library is held across such a wait (LOCK ORDER in
    ``reqhost``)."""

    def __init__(self, domain: Any, on_dispatch: "Callable[[], bool]"):
        self._domain, self._on_dispatch = domain, on_dispatch
        self._cond = threading.Condition(threading.Lock())
        self._owner: "int | None" = None
        self._depth = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        me = threading.get_ident()
        end = None if timeout is None or timeout < 0 else time.monotonic() + timeout
        with self._cond:
            if self._owner == me:
                self._depth += 1
                return True
            if self._owner is not None and self._on_dispatch():
                raise DispatchThreadRefused(str(self._domain))
            while self._owner is not None:
                if not blocking:
                    return False
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    return False
                self._cond.wait(left)
            self._owner, self._depth = me, 1
            return True

    def release(self) -> None:
        with self._cond:
            if self._owner != threading.get_ident():
                raise RuntimeError("cannot release un-acquired lock")
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._cond.notify_all()

    __enter__ = acquire

    def __exit__(self, *exc: Any) -> None:
        self.release()

    def held_here(self) -> bool:
        return self._owner == threading.get_ident()


@dataclass(frozen=True)
class ConsentPrompt:
    kind: str
    source: str
    manifest: Manifest
    manifest_sha256: str
    content: ConsentContent
    runs_as: str
    #: (0.2) the issue token of the manager that prepared this prompt
    #: ([CXC-PC-V02-RECORD-DECLINE-PROMPT-VALIDITY]); private, excluded from
    #: repr and comparison. A prompt built by hand carries none.
    _token: "str | None" = field(default=None, repr=False, compare=False)
    #: (0.3) True iff the consent gate will run for this operation: always for an
    #: install; for an upgrade when it widens, changes the EULA or changes a
    #: capability or warning ([CXC-PC-V03-CONSENT-TRIGGERS]). The web manager
    #: labels the screen by it. ``upgrade`` recomputes it from fresh bytes.
    gate: bool = field(default=True, compare=False)


#: [CXC-PC-V02-RECORD-DECLINE-PROMPT-VALIDITY] bounded: issue entries kept
MAX_ISSUED_PROMPTS = 1024
_SHA_RE = re.compile(r"[0-9a-f]{64}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


#: host-provided import packages ([CXC-PC-RUN] import-package-name-rule, r18)
HOST_PROVIDED_MODULES = ("composebus", "compose_plugins", "composeio")


def import_package(m: "Manifest | dict") -> str:
    """The top-level module of ``run.entry`` (the plug-in's import package)."""
    data = m.data if isinstance(m, Manifest) else m
    return data["run"]["entry"].split(":")[0].split(".")[0]


#: PROCESS-WIDE: in-process import package -> (id(manager), domain) holding it.
#: [CXC-PC-RUN] inprocess-collision (r19): module objects are never shared
#: between hosts or tenants; a second load is raised to subprocess instead.
_HOLDERS: "dict[str, tuple[int, str]]" = {}


def holder_of(package: str) -> "tuple[int, str] | None":
    return _HOLDERS.get(package)


def refuse_shadowing(m: Manifest, *, owned: "set[str]" = frozenset(),
                     wheel_package: "str | None" = None) -> None:
    """r18, binds every host: the import package may not shadow a host-provided
    package, a standard-library module, or any top-level module already loaded
    in the host (``owned`` = this same plug-in's current install). A package
    held by ANOTHER plug-in is not refused here: that collision is resolved by
    raising the level to subprocess (r19 inprocess-collision)."""
    top = import_package(m)
    reason = None
    if top in HOST_PROVIDED_MODULES:
        reason = "a host-provided package"
    elif top in sys.stdlib_module_names or top in sys.builtin_module_names:
        reason = "a standard-library module"
    elif top in sys.modules and top not in owned and top not in _HOLDERS:
        reason = "a module already loaded in the host process"
    if reason is not None:
        raise ManifestRefused([Refusal("run.entry", (
            f"import package {top!r} REFUSED: it would shadow {reason} "
            "([CXC-PC-RUN] import-package-name-rule)"))])
    if wheel_package is not None and wheel_package != top:
        raise ManifestRefused([Refusal("run.entry", (
            f"import package {top!r} REFUSED: the wheel's package directory is "
            f"{wheel_package!r}; they must be the same"))])


def _snapshot() -> "tuple[list, dict]":
    return list(sys.path), dict(sys.modules)


def _restore(snap: "tuple[list, dict]") -> None:
    """Put sys.path and sys.modules back EXACTLY as they were."""
    path, mods = snap
    sys.path[:] = path
    for name in [n for n in sys.modules if n not in mods]:
        del sys.modules[name]
    for name, mod in mods.items():
        if sys.modules.get(name) is not mod:
            sys.modules[name] = mod


def refuse_requirements(m: Manifest) -> None:
    """r15, binds every v0.1 host: requirements must be []."""
    reqs = m.data["requirements"]
    if reqs:
        raise ManifestRefused([Refusal(f"requirements[{i}]", f"{pin!r}: {REQUIREMENTS_V01}")
                               for i, pin in enumerate(reqs)])


@dataclass(frozen=True)
class UiExposureFinding:
    """[CXC-PC-V05-UI-EXPOSURE]: an installed plug-in that declares a ``ui`` whose latest
    granted consent line does not record "beyond-loopback", on a beyond-loopback host."""
    domain: str
    version: str
    ui: dict
    message: str


def ui_exposure_findings(host: Host) -> "tuple[UiExposureFinding, ...]":
    """List the installed plug-ins with a ``ui`` whose latest granted consent line does not
    record "beyond-loopback". Empty on a loopback host (nothing is exposed), so it is read
    for a host whose effective ``ui_exposure`` is "beyond-loopback". Reads the host's stores
    and changes nothing; the next upgrade of a listed plug-in asks for consent."""
    if check_ui_exposure(getattr(host, "ui_exposure", "loopback")) != "beyond-loopback":
        return ()
    installs = InstallStore(host.state_root / "installs.json")
    consent = ConsentStore(host.state_root / "consent.jsonl")
    out = []
    for domain in sorted(installs.domains()):
        rec = installs.get(domain)
        if rec.get("state") == "uninstalled" or not (rec.get("manifest") or {}).get("ui"):
            continue
        granted = [r for r in consent.records(domain=domain) if r.decision == "granted"]
        if not granted or granted[-1].ui_exposure != "beyond-loopback":
            out.append(UiExposureFinding(
                domain, rec.get("version", ""), rec["manifest"]["ui"],
                f"{domain} {rec.get('version', '')} declares a ui and has no consent that "
                "records beyond-loopback exposure"))
    return tuple(out)


#: (0.7) the keywords of PluginManager that are the request host's limits
REQUEST_LIMITS = ("request_queue_limit", "request_queue_bytes")
#: (0.7) the peer of an owner that is installed but has no run: its verb is ``down``
_NO_RUN = Peer(None)


class _IndexedInstalls(InstallStore):
    """(0.7) The install store, which tells the manager after each write, so that the verbs the
    installed plug-ins answer are known without a read of the file for each request."""

    def __init__(self, path, written):
        super().__init__(path)
        self._written = written

    def put(self, domain: str, record: dict) -> None:
        super().put(domain, record)
        self._written()


def _at_bound(domain: str, future: Future, bound: float) -> "BaseException | None":
    """A start's wait for its status ended at its bound: None when the status is still queued
    behind others (the start stops waiting and cancels its future: no failed tell) or was taken
    just after the bound; else the hook's error, or a TimeoutError while the hook still has it."""
    if future.cancel():
        logger.warning("plug-in %s: the host has not heard its start's status within %ss; "
                       "it waits behind earlier ones", domain, bound)
        return None
    if future.done():
        return future.exception()
    return TimeoutError(f"publish_status took the start's status for more than {bound}s")


class PluginManager(RequestHost):
    """The host-neutral manager. One per host instance. (0.6) ``host_kinds``: the kinds of
    notices that the host itself sends, beside ``watch``. ``queue_limit``, ``write_timeout_s``
    and, as keywords, ``queue_bytes`` and ``audiences_limit`` hold for the link of each plug-in
    in its own process, with the defaults of ``runner.SubprocessPlugin``.

    (0.7) It is a :class:`~compose_plugins.reqhost.RequestHost`, the host role of request and
    reply, that also carries child plug-ins: ``host_verbs`` are the verbs the host itself owns
    (each answered by an ``Owner`` given to ``register_owner``), and the keywords
    ``request_queue_limit`` (256) and ``request_queue_bytes`` (4 MiB) bound the requests that
    wait for one owner. The host's name is the ``<name>`` of its stamp ``host:<name>``."""

    def __init__(self, host: Host, *, host_kinds: "Iterable[str]" = (),
                 queue_limit: int = 1000, write_timeout_s: float = 300.0,
                 host_verbs: "Iterable[str]" = (), **more_limits: int):
        if not isinstance(host, Host):
            raise TypeError("PluginManager needs a Host")
        requests = {k: more_limits.pop(k) for k in REQUEST_LIMITS if k in more_limits}
        self._link_limits = _link_limits(queue_limit, write_timeout_s, more_limits)
        self._host_kinds = frozenset(host_kinds) | {"watch"}
        for kind in self._host_kinds:
            if not matches("notice_kind", kind):
                raise ValueError(f'host_kinds: {kind!r} is not a kind, write for example "mail"')
        # (0.5) [CXC-PC-V05-UI-EXPOSURE] rules (7), (8): read once, checked before
        # anything is created or written, never changed by the library
        self._ui_exposure = check_ui_exposure(getattr(host, "ui_exposure", "loopback"))
        self.host = host
        root = host.state_root
        self._verb_domains: "dict[str, str]" = {}
        self._peers: "dict[str, Peer]" = {}
        self._reserved_verbs: "dict[str, list[str]]" = {}
        self.installs = _IndexedInstalls(root / "installs.json", self._index_verbs)
        self.configs = ConfigStore(root / "config")
        self.consent = ConsentStore(root / "consent.jsonl")
        self._running: "dict[str, Any]" = {}
        self._status: "dict[str, str]" = {}
        #: (0.7) each domain's run generation, one more at each start and at a run's ``stopped``; a
        #: report of another one is dropped and counted. The guard is held for the check and the
        #: record only; a domain's recorded statuses reach the host through its one StatusTeller, whose
        #: thread alone calls ``publish_status`` (repeats of one state may be coalesced, and the
        #: queue is bounded: statuses_coalesced, statuses_dropped). ``_own``: a start's generation,
        #: then the future of its run's first status if that is up; ``_starts``: (run, future) for
        #: the operation to wait on
        self._gens: "dict[str, int]" = {}
        self._own: "dict[str, Any]" = {}
        self._starts: "dict[str, tuple]" = {}
        self._gen_guard = threading.Lock()
        self._tellers: "dict[str, StatusTeller]" = {}
        self._gone: "dict[str, list[Peer]]" = {}  # the peers of recorded endings, to be ended
        self.statuses_superseded = 0
        #: count of plug-in objects constructed in THIS process (in-process
        #: level) or children spawned (subprocess level): NC5's canary
        self.instantiations = 0
        #: install records whose code this manager imported in-process
        self._loaded: "dict[str, dict]" = {}
        #: (0.2) the append-only event log beside installs.json; constructing
        #: the manager never reads it ([CXC-PC-V02-INSTALL-LOG-MALFORMED-LINES])
        self.install_log = InstallLog(root / "installs.jsonl")
        #: (0.2) issued prompts, oldest first: token -> issue entry
        self._issued: "OrderedDict[str, dict]" = OrderedDict()
        self._issued_guard = threading.Lock()
        #: (0.2) ONE re-entrant lock per domain, held by install, upgrade,
        #: uninstall, enable, disable and record_decline for their whole run; (0.7) the request
        #: host's dispatch thread never waits for one that another thread holds (_DomainLock)
        self._locks: "dict[object, _DomainLock]" = {}
        #: (0.7) the plug-ins whose stop is ending their requests: their verbs are ``down``
        self._stopping: "set[str]" = set()
        self._locks_guard = threading.Lock()
        #: (0.6) domain -> the kinds that its running install or update will own
        self._reserved: "dict[str, list[str]]" = {}
        self._kinds_guard = threading.Lock()
        RequestHost.__init__(self, None, name=host.name, **requests)
        self._index_verbs()
        self._own_host_verbs(checked_verbs(host_verbs, "host_verbs"))

    # ---- (0.7) the request host of the plug-ins -------------------------------- #
    def _the_bus(self):
        return self.host.bus()

    def _own_host_verbs(self, verbs: "tuple[str, ...]") -> None:
        """The host's own verbs; one that an installed plug-in answers is refused naming it."""
        for verb in verbs:
            if verb in self._verb_domains:
                raise ValueError(f'host_verbs: "{verb}" belongs to the plug-in '
                                 f"{self._verb_domains[verb]}")
        self._host_verbs.update(verbs)

    def _index_verbs(self) -> None:
        """Which installed plug-in (disabled ones too) answers which verb."""
        index = {}
        for domain in self.installs.domains():
            rec = self.installs.get(domain) or {}
            if rec.get("state") in ("installed", "enabled", "disabled"):
                index.update({v: domain for v in Manifest(rec["manifest"]).verbs("answers")})
        self._verb_domains = index

    def _verb_owners(self, domain: str) -> "dict[str, str]":
        """Who owns which verb, but for ``domain`` itself: the host, the installed plug-ins,
        and those whose install or update runs now."""
        owners = {v: f"the plug-in {d}" for v, d in self._verb_domains.items() if d != domain}
        for other, verbs in self._reserved_verbs.items():
            owners.update({v: f"the plug-in {other}" for v in verbs if other != domain})
        owners.update({v: "the host" for v in (*self._host_verbs, *self._owners)})
        return owners

    def _check_verbs(self, m: Manifest, reserve: bool = False) -> None:
        """Refuse a verb of ``verbs.answers`` that has another owner, naming the owner; else,
        with ``reserve``, keep the verbs for ``m`` until :meth:`_operation` ends."""
        answers = m.verbs("answers")
        with self._kinds_guard:
            owners = self._verb_owners(m.domain) if answers else {}
            taken = [Refusal(f"verbs.answers[{i}]", f'"{verb}" belongs to {owners[verb]}')
                     for i, verb in enumerate(answers) if verb in owners]
            if taken:
                raise ManifestRefused(taken)
            if reserve:
                self._reserved_verbs[m.domain] = answers

    def _peer_of(self, domain: str, manifest: dict) -> Peer:
        """The peer of a plug-in about to run. One with no ``verbs`` key may ask, answer and
        watch nothing and is given no reply namespace."""
        m = Manifest(manifest)
        peer = Peer(f"plugin:{domain}", asks=m.verbs("asks"), answers=m.verbs("answers"),
                    watches=m.verbs("watches"))
        if "verbs" not in manifest:
            peer.reply_to = None
        self._peers[domain] = peer
        return peer

    def _inprocess_link(self, peer: Peer) -> dict:
        """What an in-process plug-in with ``verbs`` is given: its ``request_link``."""
        return {"request_link": HostLink(self, peer)} if peer.reply_to else {}

    def _lines_of(self, peer: Peer):
        """Where the runner sends a child's line under ``verbs/`` or ``replies/``. The message is
        measured as JSON, as an in-process one is, not with the frame around it; a line that is
        not a STATE is refused by the guard, and counted there."""
        return lambda body, namespace, size, state=True: self._submit(
            (lambda: self._decide(peer, namespace, body, json_size(body))) if state
            else lambda: self._refuse_publish(peer, namespace, "not a STATE"))

    def _owner_of(self, verb: str) -> "tuple[Peer | None, bool]":
        peer = self._owners.get(verb)
        if peer is not None:
            return peer, True
        if verb in self._host_verbs:
            return self._host_peer, False
        domain = self._verb_domains.get(verb)
        if domain is None:
            return None, False
        peer = self._peers.get(domain)
        running = (peer is not None and domain in self._running
                   and self._status.get(domain) == "running" and domain not in self._stopping)
        return (peer if running else _NO_RUN), running

    def _other_owner(self, verb: str) -> "str | None":
        if verb in self._owners:
            return "the host"
        domain = self._verb_domains.get(verb)
        return None if domain is None else f"the plug-in {domain}"

    def _watchers(self, verb: str) -> "list[Peer]":
        return [peer for domain, peer in list(self._peers.items())
                if verb in peer.watches and peer.child is not None
                and self._status.get(domain) == "running"]

    def _refused_publish(self, peer: Peer, namespace: Any, why: str) -> None:
        if peer.child is not None:
            peer.child.refused_request_publish(namespace, why)

    # ---- state ------------------------------------------------------------ #
    def state(self, domain: str) -> str:
        rec = self.installs.get(domain)
        return rec["state"] if rec else "available"

    def record(self, domain: str) -> "dict | None":
        return self.installs.get(domain)

    def status(self, domain: str) -> str:
        st = self.state(domain)
        if st != "enabled":
            return "stopped" if st in ("installed", "disabled") else st
        return self._status.get(domain, "stopped")

    @property
    def statuses_coalesced(self) -> "dict[str, int]":
        """(0.7) For each plug-in name: queued statuses that a newer one of the same state replaced
        before the host heard them (see StatusTeller)."""
        return {d: t.coalesced for d, t in list(self._tellers.items())}

    @property
    def statuses_dropped(self) -> "dict[str, int]":
        """(0.7) For each plug-in name: the oldest statuses dropped untold beyond the bound of the
        queue, ``STATUS_QUEUE_MAX`` (a ``publish_status`` slower than the statuses)."""
        return {d: t.dropped for d, t in list(self._tellers.items())}

    def _check(self, op: str, domain: str) -> str:
        st = self.state(domain)
        if st not in ALLOWED[op]:
            raise TransitionRefused(domain, st, op)
        return st

    def _set_status(self, domain: str, status: str, gen: "int | None" = None) -> None:
        """Record ``status`` (``gen`` None: the manager's own, for the present run), then tell."""
        self._record(domain, status, gen)
        self._tellers[domain].tell()

    def _record(self, domain: str, status: str, gen: "int | None" = None) -> None:
        """A run's status sink: record ``status`` at once and queue its tell; nothing here waits
        for a tell. ``gen``: the reporting run's generation (None: the present run's). A superseded
        report is dropped and counted; a run's ``stopped`` ends its generation, so what it reports
        later is dropped too. A recorded ``failed`` or ``stopped`` ends the pending requests of the
        peer of the run it was recorded for: the next caller of the domain's tell (the run, just
        after its lock) submits that."""
        with self._gen_guard:
            now = self._gens.get(domain, 0)
            if gen is not None and gen != now:
                self.statuses_superseded += 1
                return
            if gen is not None and status == "stopped":
                self._gens[domain] = now + 1
            self._status[domain] = status
            future = None
            if gen is not None and self._own.get(domain) == gen:     # the run's first status
                future = self._own[domain] = Future() if status.startswith(UP) else None
            self._teller_of(domain).put((status, future))
            if status.startswith(("failed", "stopped")) and domain in self._peers:
                self._gone.setdefault(domain, []).append(self._peers[domain])

    def _end_gone(self, domain: str) -> None:
        """Submit, with no lock held, the _owner_gone of each peer whose ending was recorded: that
        run's own peer, so a newer run's requests are never ended by it."""
        with self._gen_guard:
            peers = self._gone.pop(domain, ())
        if self._thread:
            for peer in peers:
                self._submit(lambda p=peer: self._owner_gone(p))

    def _teller_of(self, domain: str) -> StatusTeller:
        """The domain's one tell to the host's ``publish_status`` (under ``_gen_guard``). Its thread
        holds the manager weakly: a manager dropped without ``close`` is collected, and that closes
        its tellers, so their threads end; but only while the manager has started no dispatch
        thread (no request decided, no owner registered), which holds it until ``close``."""
        if domain not in self._tellers:
            me = weakref.ref(self)
            teller = self._tellers[domain] = StatusTeller(
                lambda status, d=domain: me().host.publish_status(d, status), domain,
                first=lambda d=domain: me()._end_gone(d), thread=True)
            weakref.finalize(self, teller.close, 0.0)
        return self._tellers[domain]

    # ---- consent ---------------------------------------------------------- #
    def _read(self, source) -> "tuple[ManifestFile, Manifest]":
        mf = read_manifest(source)
        m = validate_manifest(mf.data, host=self.host.name,
                              section_validator=self.host.validate_section, package=mf.package)
        refuse_requirements(m)
        rec = self.installs.get(m.domain)
        owned = ({import_package(rec["manifest"])}
                 if rec and rec.get("state") in ("installed", "enabled", "disabled") else set())
        refuse_shadowing(m, owned=owned,
                         wheel_package=mf.package.import_package
                         if mf.package.kind == "wheel" else None)
        return mf, m

    def _granted(self, m: Manifest) -> "list[str]":
        return granted_set(m, host=self.host.name, render_host_section=self.host.render_section)

    def prepare_install(self, source) -> ConsentPrompt:
        return self._issue(*self._prepare("install", source))

    def prepare_upgrade(self, source) -> ConsentPrompt:
        return self._issue(*self._prepare("upgrade", source))

    def _prepare(self, kind: str, source) -> "tuple[ConsentPrompt, object]":
        """(the prompt for ``kind``, the domain's fingerprint at prepare time),
        WITHOUT issuing a token (``_fresh`` re-reads through here; only the
        public prepare_* calls issue)."""
        mf, m = self._read(source)
        eula = None
        if "eula" in m.data:            # read by the package reader, nothing run
            ef = read_eula(mf.package, m.data["eula"])
            eula = ConsentEula(path=ef.path, text=ef.text, sha256=ef.sha256)
        with self._lock(m.domain):
            self._check(kind, m.domain)
            self._check_kinds(m)
            self._check_verbs(m)
            runs_as = self.actual_level(m.data, m.domain)
            # (0.3) the host's policy hook, at prepare and again (through _fresh)
            # inside install and upgrade; it may refuse, and it adds host warnings
            host_warnings = self._policy(m, kind)
            gate = True
            if kind == "install":
                content = render_consent(m, host=self.host.name, runs_as=runs_as,
                                         render_host_section=self.host.render_section,
                                         eula=eula, host_warnings=host_warnings,
                                         ui_exposure=self._ui_exposure)
            else:
                rec = self.installs.get(m.domain)
                content = render_consent(
                    m, host=self.host.name, runs_as=runs_as,
                    render_host_section=self.host.render_section,
                    previous_granted=rec["granted"], previous_runs_as=rec["runs_as"],
                    eula=eula, eula_changed=eula is not None
                    and eula.sha256 != rec.get("eula_sha256"),
                    host_warnings=host_warnings, ui_exposure=self._ui_exposure)
                gate = self._upgrade_gate_needed(rec, m, content, runs_as)
            if getattr(self.host, "notices_wake", True) is False:
                content = without_waking(content)
            fingerprint = self._fingerprint(m.domain)
        return (ConsentPrompt(kind, str(source), m, mf.sha256, content, runs_as, gate=gate),
                fingerprint)

    # ---- 0.3: host policy, declarations and the consent triggers ------------- #
    def _policy(self, m: Manifest, kind: str) -> "tuple[dict, ...]":
        """[CXC-PC-V03-HOST-POLICY-HOOK]: call ``Host.policy`` and return its
        warnings as plain dicts, or raise :class:`PolicyRefused` (the host's
        ``refuse``; a hook that raises, naming the exception CLASS only; a
        malformed policy or a host warning that breaks the grammar, naming the
        id). Nothing is written by a refusal."""
        who = f"{kind} of {m.domain!r} {m.version}"
        # [CXC-PC-V03-RULING-POLICY-SCOPE]: a 0.1 or 0.2 manifest is read exactly as by
        # a 0.2 library, so the hook is not asked about it
        if parse_contract(m.contract) < (0, 3):
            return ()
        try:
            pol = self.host.policy(policy_view(m.data))
        except Exception as exc:                  # noqa: BLE001 - fails closed
            raise PolicyRefused(f"{who} REFUSED: the host's policy hook raised "
                                f"{safe_class_name(exc)}; nothing was written") from None
        if not isinstance(pol, HostPolicy):
            raise PolicyRefused(f"{who} REFUSED: the host's policy hook returned "
                                f"{type(pol).__name__}, not a HostPolicy; nothing was written")
        if pol.refuse is not None:
            from .manifest import has_line_break, is_blank
            r = pol.refuse
            if not isinstance(r, str) or is_blank(r) or has_line_break(r):
                raise PolicyRefused(f"{who} REFUSED: the host's policy hook returned a "
                                    "refusal that is not a non-blank one-line string; "
                                    "nothing was written")
            raise PolicyRefused(f"{who} REFUSED by the host's policy: {r}", text=r)
        out, seen = [], set()
        for i, w in enumerate(pol.warnings or ()):
            d = ({"id": w.id, "title": w.title, "text": w.text} if isinstance(w, HostWarning)
                 else dict(w) if isinstance(w, dict) else None)
            wid = d.get("id") if d is not None else None
            label = wid if isinstance(wid, str) else f"#{i}"
            problems = warning_problem(d if d is not None else w)
            if problems:
                raise PolicyRefused(f"{who} REFUSED: the host's warning {label!r} breaks "
                                    f"the warning grammar ({problems[0][0] or 'entry'}: "
                                    f"{problems[0][1]}); nothing was written")
            if wid in seen:
                raise PolicyRefused(f"{who} REFUSED: the host's policy returned the warning "
                                    f"id {wid!r} twice; nothing was written")
            seen.add(wid)
            out.append({k: d[k] for k in ("id", "title", "text")})
        return tuple(out)

    @staticmethod
    def _declared_of(manifest: Manifest, content: ConsentContent) -> dict:
        """The ``declarations_change`` input of a package: its capabilities and
        the digest of every warning shown, plug-in's and host's."""
        return {"capabilities": sorted(manifest.capabilities),
                "warning_digests": {w.key: w.sha256 for w in content.warnings}}

    def _consent_exposure(self, manifest: Manifest) -> "str | None":
        """(0.5) [CXC-PC-V05-EXPOSURE-WIDENING] rule (1): "beyond-loopback" when this host is
        beyond-loopback and the consent page showed a declared ui; otherwise the key is omitted
        (loopback, no ui, and every refusal line)."""
        return ("beyond-loopback" if self._ui_exposure == "beyond-loopback"
                and manifest.ui is not None else None)

    def _ui_unconsented(self, manifest: "dict | None", domain: str) -> bool:
        """True iff the plug-in declares a ui and its latest GRANTED consent line does not
        record "beyond-loopback" ([CXC-PC-V05-UI-EXPOSURE] findings)."""
        if not (manifest or {}).get("ui"):
            return False
        granted = [r for r in self.consent.records(domain=domain) if r.decision == "granted"]
        return not granted or granted[-1].ui_exposure != "beyond-loopback"

    def ui_exposure_findings(self) -> "tuple[UiExposureFinding, ...]":
        return ui_exposure_findings(self.host)

    def _upgrade_gate_needed(self, old: dict, m: Manifest, content: ConsentContent,
                             runs_as: str) -> bool:
        """[CXC-PC-V03-CONSENT-TRIGGERS] rule (1): the gate runs at an upgrade that
        widens, changes the EULA, or adds or changes a capability or warning."""
        eula = content.eula
        eula_changed = eula is not None and eula.sha256 != old.get("eula_sha256")
        # (0.5) [CXC-PC-V05-UI-EXPOSURE]: on a host that exposes plug-in UIs beyond
        # loopback, adding, changing or removing `ui` is a declaration change
        # the old `ui` is read from the stored manifest, the one source a 0.4.0 upgrade also keeps
        # current; no separate record key. A plug-in whose `ui` the operator has not yet
        # consented to as beyond-loopback (a host that switched) asks at its next upgrade too.
        ui_changed = self._ui_exposure == "beyond-loopback" and (
            ui_changes((old.get("manifest") or {}).get("ui"), m.ui)
            or (m.ui is not None and self._ui_unconsented(old.get("manifest"), m.domain)))
        return bool(eula_changed or ui_changed
                    or upgrade_widens(old["granted"], content.granted, old["runs_as"], runs_as)
                    or declarations_change(
                        {"capabilities": old.get("capabilities"),
                         "warning_digests": old.get("warning_digests")},
                        self._declared_of(m, content)))

    # ---- 0.6: one owner for each kind of notice ------------------------------ #
    def _kind_owners(self, domain: str) -> "dict[str, str]":
        """Who owns which kind, but for ``domain`` itself: the host, the installed plug-ins,
        and those whose install or update runs now."""
        kinds = {d: Manifest(self.installs.get(d).get("manifest") or {}).notice_publishes
                 for d in self.installs.domains()}
        mine = kinds.get(domain, ())    # it keeps these, also when the host claims one later
        claims = [("the host", self._host_kinds)]
        claims += [(f"the plug-in {d}", theirs) for d, theirs in
                   (*kinds.items(), *self._reserved.items()) if d != domain]
        return {kind: who for who, theirs in claims for kind in theirs if kind not in mine}

    def _check_kinds(self, m: Manifest, reserve: bool = False) -> None:
        """Refuse a kind that has another owner; else, with ``reserve``, keep the kinds for
        ``m`` until :meth:`_operation` ends. The check and the reservation are one step."""
        kinds = m.notice_publishes
        with self._kinds_guard:
            owners = self._kind_owners(m.domain) if kinds else {}
            taken = [Refusal(f"notices.publishes[{i}]", f'"{kind}" belongs to {owners[kind]}')
                     for i, kind in enumerate(kinds) if kind in owners]
            if taken:
                raise ManifestRefused(taken)
            if reserve:
                self._reserved[m.domain] = kinds

    @contextmanager
    def _operation(self, source):
        """One install or update: it holds its domain's lock, and gives back at its end the
        kinds it reserved (by then they are in the install record, or free again). (spec 102)
        A source that is a staged wheel of the list is deleted at its end, on a success or a
        refusal, but not when an accept lacked a warning's tick (the screen is shown again)."""
        domain = self._peek_domain(source)
        with self._lock(domain):
            try:
                yield
            except WarningAckRefused:
                raise           # (spec 102) the consent screen is shown again: its staged wheel stays
            except BaseException:
                plugin_list.discard_staged(self.host.state_root, source)
                raise
            else:               # (spec 102) a staged wheel goes after the install or the update
                plugin_list.discard_staged(self.host.state_root, source)
            finally:
                with self._kinds_guard:
                    self._reserved.pop(domain, None)
                    self._reserved_verbs.pop(domain, None)

    # ---- the plug-in list ([SPEC:CXC-PLIST], spec 102) --------------------- #
    def _installed_version(self, domain: str) -> "str | None":
        rec = self.installs.get(domain)
        if rec and rec.get("state") in ("installed", "enabled", "disabled"):
            return rec.get("version")
        return None

    def mark(self, parsed: "plugin_list.ParsedList", *,
             environment: "plugin_list.HostEnvironment | None" = None) -> tuple:
        """One ``Availability`` per item of a ``read_list`` result, in file order."""
        return plugin_list.mark_items(parsed, environment, self.host.name, self._installed_version)

    def available(self, sources: tuple, *, environment: "plugin_list.HostEnvironment | None" = None,
                  transport=None) -> tuple:
        """One ``SourceResult`` per source, in the order given. Reads each list once and
        writes nothing; raises ``SourcesRefused`` (``bad-sources``) only for the set itself."""
        return plugin_list.available(sources, environment=environment, transport=transport,
                                     host_name=self.host.name, installed_of=self._installed_version)

    def fetch(self, entry, *, environment: "plugin_list.HostEnvironment | None" = None,
              transport=None) -> Path:
        """The Path of a staged, verified wheel (``<state_root>/downloads/<sha256>.whl``),
        or ``FetchRefused``. Installs nothing and records no consent."""
        return plugin_list.fetch_entry(entry, self.host.state_root, self.host.name,
                                       environment, transport)

    # ---- 0.2: issued prompts and record_decline ---------------------------- #
    def _lock(self, domain) -> _DomainLock:
        with self._locks_guard:
            lock = self._locks.get(domain)
            if lock is None:
                lock = self._locks[domain] = _DomainLock(
                    domain, lambda: threading.current_thread() is self._thread)
            return lock

    def _fingerprint(self, domain: str):
        """(state, version, manifest_sha256, event_seq) of the domain's install
        record, or "none" when it has none."""
        rec = self.installs.get(domain)
        if rec is None:
            return "none"
        return (rec.get("state"), rec.get("version"), rec.get("manifest_sha256"),
                rec.get("event_seq", 0))

    @staticmethod
    def _identity(prompt: ConsentPrompt) -> tuple:
        eula = prompt.content.eula
        return (prompt.kind, prompt.manifest.domain, prompt.manifest.version,
                prompt.manifest_sha256, eula.sha256 if eula is not None else None)

    def _issue(self, prompt: ConsentPrompt, fingerprint: object) -> ConsentPrompt:
        token = secrets.token_hex(16)
        entry = {"identity": self._identity(prompt), "domain": prompt.manifest.domain,
                 "manifest": prompt.manifest, "granted": tuple(prompt.content.granted),
                 "fingerprint": fingerprint,
                 "consumed": False}
        with self._issued_guard:
            self._issued[token] = entry
            while len(self._issued) > MAX_ISSUED_PROMPTS:
                self._issued.popitem(last=False)          # evict the oldest
        return ConsentPrompt(prompt.kind, prompt.source, prompt.manifest,
                             prompt.manifest_sha256, prompt.content, prompt.runs_as,
                             _token=token, gate=prompt.gate)

    def record_decline(self, prompt: ConsentPrompt, *, decided_by: str) -> ConsentRecord:
        """[CXC-PC-V02-RECORD-DECLINE]: append exactly ONE ``refused`` consent
        record for a prompt THIS manager prepared and that is still fresh, and
        return it. It writes nothing else: it never installs, upgrades,
        uninstalls, enables, disables or configures, never calls the gate or any
        Host method, never contacts or reads the plug-in, and reads only
        installs.json ([CXC-PC-V02-RECORD-DECLINE-SIDE-EFFECTS]). Raises
        :class:`PromptNotPrepared` or :class:`PromptStale`, writing nothing
        ([CXC-PC-V02-RECORD-DECLINE-PROMPT-VALIDITY])."""
        if not isinstance(prompt, ConsentPrompt):
            raise PromptNotPrepared()
        token = prompt._token
        with self._issued_guard:
            entry = self._issued.get(token) if isinstance(token, str) else None
        if entry is None:
            raise PromptNotPrepared()
        try:
            identity = self._identity(prompt)
        except Exception:               # noqa: BLE001 - a replaced field of another type
            raise PromptNotPrepared() from None
        if identity != entry["identity"]:
            raise PromptNotPrepared()
        domain = entry["domain"]
        with self._lock(domain):
            if entry["consumed"]:
                raise PromptStale("the prompt was already declined")
            if self._fingerprint(domain) != entry["fingerprint"]:
                raise PromptStale(f"the install state of {domain} changed since the "
                                  "prompt was prepared")
            record = make_record(       # built (and checked) BEFORE the append
                manifest=entry["manifest"], manifest_sha256=identity[3],
                granted=entry["granted"], decided_by=decided_by, host=self.host.name,
                decision="refused", eula_sha256=identity[4])
            self.consent.append(record)
            entry["consumed"] = True
        return record

    def _gate(self, prompt: ConsentPrompt, operator, accepted,
              acks: "tuple[tuple[str, str], ...] | None" = None) -> ConsentRecord:
        if not accepted:
            # [CXC-PC-V03-RULING-REFUSE-BEFORE-GATE]: the operator's refusal is
            # recorded WITHOUT calling the host's gate and without checking any
            # acknowledgement, so a grant can never be thrown away after the gate ran.
            # The refusal stays a consent record (CXC-PC-CONSENT-RECORD keeps refusals)
            # and one `decline` entry; nothing else changes.
            eula = prompt.content.eula
            record = make_record(
                manifest=prompt.manifest, manifest_sha256=prompt.manifest_sha256,
                granted=prompt.content.granted, decided_by=operator or "unattributed",
                host=self.host.name, decision="refused",
                eula_sha256=eula.sha256 if eula is not None else None)
            self.consent.append(record)
            self._decline(prompt, operator, record)
            if prompt.kind == "upgrade":      # rulings r27 F1: the spec's exact message
                raise OperatorDeclined(
                    f"upgrade of '{prompt.manifest.domain}' {prompt.manifest.version} "
                    "DECLINED by the operator; nothing changed")
            raise ConsentDenied(f"{prompt.kind} of {prompt.manifest.domain!r} "
                                f"{prompt.manifest.version} REFUSED by the operator "
                                f"(decided_by {record.decided_by!r}); the consent gate was "
                                "not called; nothing changed")
        decision = self.host.consent_gate(ConsentRequest(
            kind=prompt.kind, domain=prompt.manifest.domain, version=prompt.manifest.version,
            manifest_sha256=prompt.manifest_sha256, content=prompt.content,
            operator=operator, accepted=accepted))
        eula = prompt.content.eula
        granted = decision.decision == "granted"
        if granted and prompt.content.warnings and acks is None:
            # a gate that waits for a person granted while the caller passed no
            # valid acknowledgement of the warnings: nothing is recorded
            first = prompt.content.warnings[0].key
            raise WarningAckRefused(
                f"{prompt.kind} REFUSED: the gate granted but no acknowledgement of the "
                f"warnings was given (first unacknowledged: {first!r}); nothing recorded",
                key=first)
        record = make_record(
            manifest=prompt.manifest, manifest_sha256=prompt.manifest_sha256,
            granted=prompt.content.granted, decided_by=decision.decided_by,
            host=self.host.name, decision=decision.decision,
            eula_sha256=eula.sha256 if eula is not None else None,
            acknowledged_warnings=acks if granted else None,
            ui_exposure=self._consent_exposure(prompt.manifest) if granted else None)
        self.consent.append(record)
        if not granted:
            # (0.3) [CXC-PC-V03-LIFECYCLE-RECORD] decline entry; a failure to
            # append it is swallowed so the caller sees ConsentDenied
            self._decline(prompt, operator, record)
            raise ConsentDenied(f"{prompt.kind} of {prompt.manifest.domain!r} "
                                f"{prompt.manifest.version} REFUSED at the consent gate "
                                f"(decided_by {decision.decided_by!r}); nothing changed")
        return record

    @staticmethod
    def _check_acks(prompt: ConsentPrompt, given: object, accepted: bool, op: str,
                    gate_runs: bool) -> "tuple[tuple[str, str], ...] | None":
        """[CXC-PC-V03-WARNING-ACK] rule (3): before the gate, nothing recorded
        and nothing placed. Returns the (key, sha256) pairs to record, or None
        when there is nothing to record (no warning, no gate, or a refusal that
        carries no acknowledgement)."""
        if not accepted:                     # [CXC-PC-V03-RULING-REFUSE-BEFORE-GATE]
            return None
        shown = {w.key: w.sha256 for w in prompt.content.warnings}
        if not shown:
            if given:
                k = sorted(map(str, given))[0]
                raise WarningAckRefused(
                    f"{op} REFUSED: acknowledged_warnings was given ({k!r}) but neither the "
                    "manifest nor the host declares a warning", key=k)
            return None
        if not gate_runs:
            return None
        if given is None or given == {}:      # D2: an empty mapping counts as none
            given = {}
        if not isinstance(given, dict):
            raise WarningAckRefused(f"{op} REFUSED: acknowledged_warnings must be a mapping "
                                    "from '<source>:<id>' to the sha256 shown", key=None)
        missing = [k for k in sorted(shown) if k not in given]
        if missing:
            raise WarningAckRefused(
                f"{op} REFUSED: warning {missing[0]!r} was not acknowledged "
                "(acknowledged_warnings has no entry for it)"
                + (f"; also unacknowledged: {missing[1:]!r}" if missing[1:] else ""),
                key=missing[0], keys=tuple(missing))
        for key in sorted(given, key=str):
            if key not in shown:
                raise WarningAckRefused(
                    f"{op} REFUSED: acknowledged_warnings names {str(key)!r}, which is not "
                    "a warning shown to the operator", key=str(key))
        for key in sorted(shown):
            digest = given[key]
            if not isinstance(digest, str) or _SHA_RE.fullmatch(digest) is None:
                raise WarningAckRefused(
                    f"{op} REFUSED: the digest for warning {key!r} is not 64 lowercase hex "
                    "characters", key=key)
            if digest != shown[key]:
                raise WarningAckRefused(
                    f"{op} REFUSED: the digest for warning {key!r} does not match the text "
                    f"now declared (shown {shown[key]}, given {digest})", key=key)
        return tuple(sorted(shown.items()))

    def _check_operator(self, operator: object, source: object = None) -> None:
        """[CXC-PC-V03-LIFECYCLE-RECORD] boundary-case: a blank, multi-line or
        over-long operator is never written: the operation raises the existing
        :class:`InstallLogRefused` before any side effect. (spec 102) A ``source``
        that is a staged wheel of the list is deleted with that refusal."""
        if operator_problem(operator) is not None:
            plugin_list.discard_staged(self.host.state_root, source)
            raise InstallLogRefused(self.install_log.path, "ValueError")

    @staticmethod
    def _check_eula(prompt: ConsentPrompt, consented: object, op: str) -> None:
        """[CXC-PC-V02-EULA-HASH-RECORD] bound-to-the-shown-text: before the
        gate, nothing recorded and nothing placed."""
        eula = prompt.content.eula
        if eula is None:
            if consented is not None:
                raise EulaShaMismatch(
                    f"{op} REFUSED: consented_eula_sha256 was given ({consented!r}) but the "
                    "manifest declares no eula", expected=consented, actual=None)
            return
        if consented is None:
            raise EulaShaMismatch(
                f"{op} REFUSED: the manifest declares eula {eula.path!r} and "
                f"consented_eula_sha256 was not given (the sha256 of the EULA the "
                f"operator was shown; actual (file) {eula.sha256})",
                expected=None, actual=eula.sha256)
        if not isinstance(consented, str) or _SHA_RE.fullmatch(consented) is None:
            raise EulaShaMismatch(
                f"{op} REFUSED: consented_eula_sha256 {consented!r} is not 64 lowercase "
                f"hex characters", expected=consented, actual=eula.sha256)
        if consented != eula.sha256:
            raise EulaShaMismatch(
                f"{op} REFUSED: consented_eula_sha256 mismatch for eula {eula.path!r} of "
                f"{prompt.source}: expected (consented) {consented}, actual (file) "
                f"{eula.sha256}", expected=consented, actual=eula.sha256)

    # ---- 0.2: the install event log ------------------------------------- #
    def _event(self, event: str, domain: str, from_state: str, to_state: str,
               version: str, sha256: str, recorded: "ConsentRecord | None" = None,
               *, operator: "str | None" = None, data: "str | None" = None) -> int:
        """Append one event BEFORE the snapshot write; returns its seq. Any
        failure is :class:`InstallLogRefused` naming the log path and the error's
        CLASS only ([CXC-PC-V02-INSTALL-LOG-FAILURE-TEXT]). (0.3) The entry also
        carries ``operator``, ``result`` and ``consent_id`` (and ``data`` on an
        ``uninstall``) ([CXC-PC-V03-LIFECYCLE-RECORD])."""
        try:
            if recorded is not None:
                rec_obj, basis = recorded, "recorded"
            else:
                granted = [r for r in self.consent.records(domain=domain)
                           if r.decision == "granted"]
                rec_obj, basis = (granted[-1], "carried") if granted else (None, "none")
            entry = {
                "at": _now(), "host": self.host.name, "event": event, "domain": domain,
                "from_state": from_state, "to_state": to_state, "version": version,
                "manifest_sha256": sha256,
                "consent": rec_obj.to_json() if rec_obj is not None else None,
                "consent_basis": basis, "operator": operator, "result": "ok",
                "consent_id": consent_id(rec_obj) if rec_obj is not None else None}
            if event == "uninstall":
                entry["data"] = data
            return self.install_log.append(entry)
        except InstallLogRefused:
            raise
        except Exception as exc:
            raise InstallLogRefused(self.install_log.path, safe_class_name(exc)) from exc

    def _decline(self, prompt: ConsentPrompt, operator: "str | None",
                 refused: "ConsentRecord | None") -> None:
        """Append the ``decline`` entry of an operator's refusal
        ([CXC-PC-V03-LIFECYCLE-RECORD-WRITE] (2)): after the refusal, with nothing
        to write ahead of, and a failure to append it is swallowed so the caller
        sees the original ``ConsentDenied`` or ``OperatorDeclined``. ``refused``
        is the refused consent record just appended, or None at a no-gate upgrade."""
        try:
            m = prompt.manifest
            st = self.state(m.domain)
            self.install_log.append({
                "at": _now(), "host": self.host.name, "event": "decline",
                "domain": m.domain, "from_state": st, "to_state": st,
                "version": m.version, "manifest_sha256": prompt.manifest_sha256,
                "consent": refused.to_json() if refused is not None else None,
                "consent_basis": "recorded" if refused is not None else "none",
                "operator": operator, "result": "declined",
                "consent_id": consent_id(refused) if refused is not None else None})
        except BaseException:                    # noqa: BLE001 - the original error wins
            pass

    @contextmanager
    def _write_ahead(self, seq: int, domain: str, from_state: str, to_state: str,
                     version: str, sha256: str, operator: "str | None" = None):
        """Between an event's append and the end of its snapshot write: on any
        failure append an ``abort`` event (reason = the exception's CLASS name),
        then re-raise the original error unchanged. A failure to append the
        abort is swallowed."""
        try:
            yield
        except BaseException as exc:
            try:
                self.install_log.append({
                    "at": _now(), "host": self.host.name, "event": "abort", "domain": domain,
                    "from_state": from_state, "to_state": to_state, "version": version,
                    "manifest_sha256": sha256, "consent": None, "consent_basis": "none",
                    "operator": operator, "result": "aborted", "consent_id": None,
                    "aborts_seq": seq, "reason": safe_class_name(exc)})
            except BaseException:        # noqa: BLE001 - the original error wins
                pass
            raise

    def install_log_findings(self) -> "tuple[InstallLogFinding, ...]":
        """[CXC-PC-V02-INSTALL-LOG-FINDINGS-METHOD]: what the log and
        installs.json do not agree on, and every malformed line. Reads both
        afresh, caches nothing, writes nothing, never raises; ``()`` means
        nothing to report. Nothing is ever repaired or blocked because of a
        finding ([CXC-PC-V02-INSTALL-LOG-DIVERGENCE] no-repair-no-block)."""
        return _install_log_findings(self.install_log.path, self.installs.path)

    def _peek_domain(self, source):
        """The domain a package claims (for the per-domain lock); None when the
        manifest cannot be read (the operation then refuses as in 0.1)."""
        try:
            d = read_manifest(source).data.get("domain")
        except Exception:               # noqa: BLE001
            return None
        return d if isinstance(d, str) else None

    def _fresh(self, kind: str, source, consented_sha256: str) -> ConsentPrompt:
        """Re-read the package and verify it is the one shown at consent; the
        prompt used from here on is built from THESE bytes."""
        prompt, _ = self._prepare(kind, source)
        verify_manifest_sha256(consented_sha256, read_manifest(source))
        if prompt.manifest_sha256 != consented_sha256:
            raise ManifestShaMismatch(expected=consented_sha256, actual=prompt.manifest_sha256,
                                      location=str(source))
        self._check_kinds(prompt.manifest, reserve=True)
        self._check_verbs(prompt.manifest, reserve=True)
        return prompt

    # ---- install ---------------------------------------------------------- #
    def install(self, source, *, consented_sha256: str, operator: "str | None",
                accepted: bool, consented_eula_sha256: "str | None" = None,
                acknowledged_warnings: "dict[str, str] | None" = None) -> dict:
        self._check_operator(operator, source)
        with self._operation(source):
            prompt = self._fresh("install", source, consented_sha256)
            if accepted:      # rulings r27 A2: a refuse checks neither the EULA sha nor acks
                self._check_eula(prompt, consented_eula_sha256, "install")
            acks = self._check_acks(prompt, acknowledged_warnings, accepted, "install", True)
            record = self._gate(prompt, operator, accepted, acks)
            m = prompt.manifest
            was = self.state(m.domain)
            seq = self._event("install", m.domain, was, "installed", m.version,
                              prompt.manifest_sha256, recorded=record, operator=operator)
            with self._write_ahead(seq, m.domain, was, "installed", m.version,
                                   prompt.manifest_sha256, operator):
                path = self._place_code(source, m.domain, prompt.manifest_sha256)
                rec = {"domain": m.domain, "version": m.version, "state": "installed",
                       "manifest_sha256": prompt.manifest_sha256, "manifest": m.data,
                       "granted": list(prompt.content.granted), "runs_as": prompt.runs_as,
                       "consented_runs_as": prompt.runs_as,
                       "path": str(path), "installed_at": _now(), "event_seq": seq}
                if prompt.content.eula is not None:
                    rec["eula_sha256"] = prompt.content.eula.sha256
                rec.update(self._declared_keys(m, prompt.content))
                self.installs.put(m.domain, rec)
            return rec

    def _declared_keys(self, m: Manifest, content: ConsentContent) -> dict:
        """The two optional record keys of [CXC-PC-V03-STORES-COMPAT] installs-json:
        ``capabilities`` (sorted) and ``warning_digests``, each omitted when empty."""
        d = self._declared_of(m, content)
        return {k: v for k, v in d.items() if v}

    def _place_code(self, source, domain: str, sha256: str) -> Path:
        """Copy (directory) or unpack (wheel, zipfile only) into a staging dir,
        then rename into ``<install_root>/<domain>``. Nothing is run."""
        root = self.host.install_root
        staging = root / f".staging-{domain}"
        target = root / domain
        if staging.exists():
            shutil.rmtree(staging)
        src = Path(str(source))
        try:
            if src.is_dir():
                shutil.copytree(src, staging, symlinks=False,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                staging.mkdir()
                base = staging.resolve()
                with zipfile.ZipFile(src) as zf:
                    for info in zf.infolist():
                        dest = (staging / info.filename).resolve()
                        if base not in dest.parents and dest != base:
                            raise PluginContractRefusal(
                                f"install REFUSED: wheel member {info.filename!r} "
                                "would land outside the install root")
                    zf.extractall(staging)
            # the placed copy must still be the consented manifest (TOCTOU)
            verify_manifest_sha256(sha256, read_manifest(
                staging if src.is_dir() else staging / _wheel_pkg(src)))
            if target.exists():
                shutil.rmtree(target)
            os.replace(staging, target)
        except BaseException:
            if staging.exists():
                shutil.rmtree(staging)
            raise
        return target

    def _code_root(self, rec: dict) -> Path:
        """The directory holding the plug-in's import package."""
        p = Path(rec["path"])
        top = rec["manifest"]["run"]["entry"].split(":")[0].split(".")[0]
        if (p / top).exists():
            return p
        raise PluginContractRefusal(f"installed code for {rec['domain']!r} has no "
                                    f"package {top!r} under {p}")

    # ---- config ----------------------------------------------------------- #
    def configure(self, domain: str, config: Any, *, operator: "str | None" = None) -> None:
        """Validate ``config`` and store it. A config that the plug-in's schema
        refuses raises :class:`ConfigRefused` before anything is written, and the
        running plug-in is not touched; a drifted plug-in is refused with
        :class:`DriftRefused` in any state. (0.3) Like every state-changing operation it
        appends one ``configure`` entry BEFORE the store write, and takes no consent gate
        ([CXC-PC-V03-LIFECYCLE-RECORD-WRITE] (1); [CXC-PC-V03-CONSENT-TRIGGERS] (2));
        the entry records THAT the config changed, never what it became."""
        self._check_operator(operator)
        with self._lock(domain):
            was = self._check("configure", domain)
            rec = self.installs.get(domain)
            self._refuse_invalid_config(domain, rec, config)
            seq = self._event("configure", domain, was, was, rec["version"],
                              rec["manifest_sha256"], operator=operator)
            with self._write_ahead(seq, domain, was, was, rec["version"],
                                   rec["manifest_sha256"], operator):
                self.configs.put(domain, config)

    def _refuse_invalid_config(self, domain: str, rec: dict, config: Any) -> None:
        """Refuse a drifted plug-in, then ask the validator a start asks
        (``config_errors`` on the plug-in's own ``Config``) about the value as it
        would be read back from the store. Nothing is imported into the host: a run
        in the host's process answers with the class it loaded, and any other
        plug-in is asked in the probe child."""
        try:
            config = json.loads(json.dumps(config))
        except (TypeError, ValueError) as exc:
            raise ConfigRefused(domain, [not_json_reason(config)
                                         or f"config:<root>: not JSON ({type(exc).__name__})"])
        run = self._running.get(domain)
        if isinstance(run, InprocessPlugin) and not self.status(domain).startswith(
                ("failed", "stopped")):
            check_drift(rec["manifest"], run.cls, "configure")
            errs = config_errors(run.cls.Config, config)
        else:
            code_root = str(self._code_root(rec))
            errs = self._checked_probe(rec, code_root, config, "configure")["config_errors"]
        if errs:
            raise ConfigRefused(domain, errs)

    # ---- enable / disable ------------------------------------------------- #
    def enable(self, domain: str, *, operator: "str | None" = None) -> str:
        self._check_operator(operator)
        with self._lock(domain):
            status = self._enable(domain, operator)
            start = self._starts.pop(domain, None)
        failed = self._heard(domain, start)
        if failed is not None:
            raise failed
        return status

    def _enable(self, domain: str, operator: "str | None" = None,
                ui_args: "dict | None" = None) -> str:
        was = self._check("enable", domain)
        *launch, undo = self._checked(domain, ui_args)
        rec, level = launch[0], launch[1]
        rec["state"] = "enabled"
        rec["runs_as"] = level
        try:   # (0.2) the SAME undo covers the event append and the snapshot write
            seq = self._event("enable", domain, was, "enabled", rec["version"],
                              rec["manifest_sha256"], operator=operator)
            with self._write_ahead(seq, domain, was, "enabled", rec["version"],
                                   rec["manifest_sha256"], operator):
                rec["event_seq"] = seq
                self.installs.put(domain, rec)
        except BaseException:
            if undo is not None:
                undo()
            raise
        return self._launch(domain, *launch)

    def resume(self, domain: str) -> str:
        """Start a plug-in the operator already enabled (a host calls it after a
        restart). It checks as enable does, asks no consent and writes nothing to the
        library's stores; a start that fails is ``failed(<reason>)``, the record stays enabled.
        The library stops what it started (runner, run, subscriptions); what the plug-in's
        own ``start`` began before it raised is the plug-in's to end. A run that is there
        but stopped or failed is cleared and started again."""
        with self._lock(domain):
            st = self.state(domain)
            if st != "enabled":
                raise TransitionRefused(domain, st, "resume")
            if domain in self._running and not self.status(domain).startswith(
                    ("failed", "stopped")):
                return self.status(domain)
            try:
                self._clear(domain)                # a failed attempt: clear it, try again
                status = self._launch(domain, *self._checked(domain, None)[:-1])
            except BaseException as exc:           # drift, import, port, start: the plug-in's
                try:
                    self._clear(domain)            # whatever started is stopped, then reported
                except (Exception, SystemExit):
                    pass
                if not isinstance(exc, (Exception, SystemExit)):
                    raise                          # KeyboardInterrupt goes through
                self._set_status(domain, f"failed({type(exc).__name__}: {exc})")
                return self.status(domain)
            start = self._starts.pop(domain, None)
        failed = self._heard(domain, start, record=True)
        if failed is not None and not isinstance(failed, (Exception, SystemExit)):
            raise failed
        return status if failed is None else self.status(domain)

    def _heard(self, domain: str, start: "tuple | None", record: bool = False
               ) -> "BaseException | None":
        """(0.7) With no lock held: wait, at most the start's own bound, for the host to take the
        status of the start's run that says it is up, and for that alone (a failed tell of it is a
        failed start, as in 0.5.3). Returned: that status's hook error, or a TimeoutError when the
        host is still in the hook with it at the bound; the run, if it is still the present one, is
        then stopped and (``record``) ``failed(...)`` recorded. A status still queued behind others
        at the bound is no failed tell: the start keeps its run. A start on the domain's teller
        thread (a hook's) cannot wait for its own tell, and does not. A start that stops waiting
        cancels the future, so its queued status may then be coalesced or dropped like any other."""
        if start is None:
            return None
        run, future = start
        if threading.current_thread() is self._tellers[domain]._thread:
            future.cancel()
            return None
        bound = getattr(run, "start_timeout", SubprocessPlugin.start_timeout)
        try:
            future.result(bound)
            return None
        except FutureTimeout:
            exc = _at_bound(domain, future, bound)
            if exc is None:
                return None
        except BaseException as raised:            # the hook's own error
            exc = raised
        lock = self._lock(domain)
        try:
            lock.acquire()
        except DispatchThreadRefused:              # on the dispatch thread, held by another
            raise DispatchThreadRefused(domain, cause=exc, status=self.status(domain)) from exc
        try:
            if self._running.get(domain) is run:
                try:
                    self._clear(domain)
                except (Exception, SystemExit):
                    pass
                if record:
                    self._set_status(domain, f"failed({type(exc).__name__}: {exc})")
        finally:
            lock.release()
        return exc

    def _clear(self, domain: str) -> None:
        """Stop and drop an attempt; if its stop raises, its subscriptions go all the same."""
        run = self._running.get(domain)
        try:
            self._stop(domain)
        finally:
            if isinstance(run, InprocessPlugin) and run.bus is not None:
                run.bus.unsubscribe_all()

    def _checked(self, domain: str, ui_ahead: "dict | None") -> tuple:
        """The checks enable and resume share; writes nothing."""
        rec = self.installs.get(domain)
        level = self.actual_level(rec["manifest"], domain,
                                  consented=rec.get("consented_runs_as"))
        config = self.configs.get(domain)
        code_root = str(self._code_root(rec))
        undo = cls = None
        ui_args: dict = {}
        given = {"data_dir": os.path.abspath(self._data_folder(domain))}
        if level == "inprocess":
            snap = _snapshot()                         # r18: enable is ATOMIC
            prev_loaded = self._loaded.get(domain)

            def undo() -> None:
                """Put _loaded, _HOLDERS, sys.path and sys.modules back exactly
                as they were before this attempt (base r24 CXC-PC-RUN
                import-package-name-rule: for ANY failure)."""
                if prev_loaded is None:
                    self._loaded.pop(domain, None)
                    if _HOLDERS.get(import_package(rec["manifest"])) == self._key(domain):
                        del _HOLDERS[import_package(rec["manifest"])]
                else:
                    self._loaded[domain] = prev_loaded
                _restore(snap)
            try:
                cls = self._import_inprocess(rec, code_root)
                self._loaded[domain] = rec
                _HOLDERS[import_package(rec["manifest"])] = self._key(domain)
                check_drift(rec["manifest"], cls)      # refuses; state stays put
                errs = config_errors(cls.Config, config)
            except BaseException:
                undo()
                raise
        else:
            errs = self._checked_probe(rec, code_root, config, "enable")["config_errors"]
            if rec["manifest"].get("ui") and not errs:
                # [CXC-PC-V05-UI-PROCESS] rule (2): the HOST assigns the port; a bad one
                # is refused HERE, before anything is written
                ui_args = ui_ahead or self._ui_args(domain, rec["manifest"]["ui"])
        if "home_network" in (rec["manifest"].get("ui") or {}):
            given["ui_home"] = ui_args.get("ui_home")    # only a plug-in that asks gets it
        return rec, level, cls, errs, {**ui_args, "given": given}, code_root, config, undo

    def _launch(self, domain: str, rec: dict, level: str, cls, errs, ui_args: dict,
                code_root: str, config: Any) -> str:
        with self._gen_guard:
            gen = self._gens[domain] = self._gens.get(domain, 0) + 1
            teller = self._teller_of(domain)
        if errs:
            self._set_status(domain, f"parked({'; '.join(errs)})")
            return self.status(domain)
        given = ui_args.pop("given")
        ui_args.pop("ui_home", None)             # it is in ``given``
        sink = lambda status, d=domain, g=gen: self._record(d, status, g)  # noqa: E731
        peer = self._peer_of(domain, rec["manifest"])
        if level == "inprocess":
            run = InprocessPlugin(cls, cls.Config(**config), self.host.bus(), sink,
                                  ui=bool(rec["manifest"].get("ui")))
            given.update(self._inprocess_link(peer))
        else:
            m = Manifest(rec["manifest"])
            run = SubprocessPlugin(domain=domain, entry=rec["manifest"]["run"]["entry"],
                                   sys_path=[code_root], config=config, bus=self.host.bus(),
                                   publishes=set(m.publishes), subscribes=set(m.subscribes),
                                   notice_publishes=m.notice_publishes,
                                   notice_subscribes=m.notice_subscribes,
                                   on_status=sink, requests=self._lines_of(peer),
                                   reply_to=peer.reply_to, **self._link_limits, **ui_args)
            peer.child = run
        self.instantiations += 1
        run.given = given
        tell_through(run, teller)
        self._running[domain] = run
        with self._gen_guard:
            self._own[domain] = gen
        run.start()
        with self._gen_guard:
            own = self._own.pop(domain, None)
        if isinstance(own, Future):
            self._starts[domain] = (run, own)
        return self.status(domain)

    def _ui_args(self, domain: str, ui: dict) -> dict:
        """What the host says about a plug-in's page for ONE launch in its own process."""
        return {"ui_port_arg": ui_port_arg_tokens(ui["port_arg"]),
                "ui_port": self._assigned_ui_port(domain),
                "ui_home": self._ui_home(domain) if "home_network" in ui else None}

    def _ui_home(self, domain: str) -> "dict | None":
        """(0.6) The host's answer for ONE launch. A raise counts as None; another value than
        the two is refused. No text here holds the answer, since the token is in it."""
        try:
            home = self.host.ui_home(domain)
        except Exception as exc:                 # noqa: BLE001 - the page stays at home's door
            logger.warning("plug-in %s: ui_home raised %s; it counts as None", domain,
                           safe_class_name(exc))
            return None
        problem = _ui_home_problem(home)
        if problem is not None:
            raise PluginContractRefusal(
                f"ui_home REFUSED for {domain!r}: {problem}; the host must return None or "
                '{"host": "<IPv4 address>", "token": "<text>"}')
        return home

    def _assigned_ui_port(self, domain: str) -> int:
        """The host's port for ONE launch, validated here, before the operation that
        needs it records anything (an upgrade calls this ahead of its own record)."""
        port = self.host.assign_ui_port(domain)
        if type(port) is not int or not 1 <= port <= 65535:
            raise PluginContractRefusal(
                f"assign_ui_port REFUSED for {domain!r}: it returned {port!r}; the host must "
                "assign an int from 1 to 65535")
        return port

    def ui_state(self, domain: str) -> str:
        """(0.5.1) [CXC-PC-V05-UI-PROCESS] rule (8): "none" (no ``ui`` declared),
        "not-running" (``ui`` at the subprocess level, no runner up), "running"
        (``ui`` at the subprocess level, runner up with ``ui_port`` set) or
        "unavailable-inprocess" (``ui`` at the in-process level). Read-only: it
        writes nothing, opens nothing and never contacts the plug-in."""
        rec = self._installed_for_ui(domain, "ui_state")
        if not (rec.get("manifest") or {}).get("ui"):
            return "none"
        # the level of the run in this manager, else the STORED one: no host callback
        # ([CXC-PC-V05-UI-PROCESS] rule (8))
        run = self._running.get(domain)
        level = rec.get("runs_as")
        if level not in ISOLATION_LEVELS:
            level = rec.get("consented_runs_as")
        level = getattr(run, "level", level)
        if level == "inprocess":
            return "unavailable-inprocess"
        is_up = getattr(run, "is_up", None)
        return "running" if callable(is_up) and is_up() else "not-running"

    def _installed_for_ui(self, domain: str, what: str) -> dict:
        rec = self.installs.get(domain)
        if not rec or rec.get("state") not in ("installed", "enabled", "disabled"):
            raise PluginContractRefusal(f"{what} REFUSED for {domain!r}: it is not installed")
        return rec

    def ui_port(self, domain: str) -> "int | None":
        """(0.5.1) The port the host assigned to the RUNNING plug-in's runner, else
        None. Read-only: no host call, no contact with the plug-in. A host that keeps
        the default ``assign_ui_port`` reads the port here for its health probe."""
        self._installed_for_ui(domain, "ui_port")
        run = self._running.get(domain)
        is_up = getattr(run, "is_up", None)
        if callable(is_up) and is_up():
            return getattr(run, "ui_port", None)
        return None

    def tab(self, domain: str) -> "dict | None":
        """(0.6) The tab that the plug-in asks for: ``after``, the host's page above it, and
        ``badge``, the kind of notice whose number it shows, each None when not asked for.
        None for a plug-in without ``tab``. Read-only."""
        tab = self._installed_for_ui(domain, "tab")["manifest"].get("tab")
        return None if tab is None else {key: tab.get(key) for key in ("after", "badge")}

    def link_counts(self, domain: str) -> "dict[str, int]":
        """(0.6) The counts of the plug-in's present run in its own process; {} without one."""
        run = self._running.get(domain)
        return run.counts() if isinstance(run, SubprocessPlugin) else {}

    def _import_inprocess(self, rec: dict, code_root: str) -> type:
        top = rec["manifest"]["run"]["entry"].split(":")[0].split(".")[0]
        if self.collision(rec["manifest"], rec["domain"]) is not None:
            # unreachable: actual_level raised it to subprocess. Never purge or
            # replace another host's modules.
            raise PluginContractRefusal(f"in-process load of {top!r} refused: held by "
                                        "another host ([CXC-PC-RUN] inprocess-collision)")
        for name in [n for n in sys.modules if n == top or n.startswith(top + ".")]:
            del sys.modules[name]          # an upgraded package must not reuse old code
        if code_root not in sys.path:
            sys.path.insert(0, code_root)
        try:
            return resolve_entry(rec["manifest"]["run"]["entry"])
        except PluginContractRefusal:
            raise
        except Exception as exc:
            raise _unresolved(rec, f"{type(exc).__name__}: {exc}", "enable")

    def _checked_probe(self, rec: dict, code_root: str, config: Any, op: str) -> dict:
        """The probe's verdict on an installed plug-in, refused if its entry does
        not resolve or has drifted from the consented manifest."""
        probe = self._probe(rec, code_root, config, op)
        if probe["resolve_error"]:
            raise _unresolved(rec, probe["resolve_error"], op)
        diffs = _probe_drift(rec["manifest"], probe)
        if diffs:
            raise DriftRefused(rec["domain"], diffs, op=op)
        return probe

    def _probe(self, rec: dict, code_root: str, config: Any, op: str) -> dict:
        """The verdict comes back on a dedicated fd with a nonce, never stdout."""
        return run_probe(rec["manifest"]["run"]["entry"], [code_root], config,
                         what=f"{op} of {rec['domain']!r}")

    def tick(self) -> None:
        """A status tick: in-process plug-ins are asked ``health_reason()``."""
        for run in list(self._running.values()):
            run.tick()

    def _stop(self, domain: str) -> None:
        """Stop the domain's run. (0.7) First its pending requests are ended, on the dispatch
        thread, before the run's stop could write what waits; from then until the run is gone
        its verbs are ``down``, so nothing new is queued to it. This waits for that thread with
        the plug-in's lock held: a done-callback or hook of those endings that calls a lifecycle
        method of this plug-in is refused (_DomainLock), never waited for. Once the run's stop
        has returned, the peer of a plug-in in this process may ask no verb: one that kept its
        ``request_link`` is refused (``not-allowed``) from then on: that right ends at a mark
        taken when the run's stop returned, behind the requests it handed off before
        (``_end_asks``). A plug-in in its own process takes no such mark when its stop returns:
        its right to ask ends when the run's stop, the process reaped, closes its link (THE END
        OF A LINK in ``runner``). One whose stop raised takes the mark. What the run's last
        requests get, in the cases the tests run, and the exceptions that are known: WHEN A
        STOPPED RUN ASKS NO MORE in ``reqhost``."""
        peer = self._peers.get(domain)
        self._stopping.add(domain)
        try:
            if peer is not None and self._thread is not None:
                self._call(lambda: self._owner_gone(peer))
            run = self._running.pop(domain, None)
        finally:
            self._stopping.discard(domain)
        if run is not None:
            returned = False
            try:
                run.stop()
                returned = True
            finally:
                if peer is not None and self._peers.get(domain) is peer \
                        and not (returned and peer.child is run):
                    self._end_asks(peer)        # a kept request_link asks no more
            if isinstance(run, InprocessPlugin):
                rec = self.installs.get(domain)
                if rec:
                    code_root = str(Path(rec["path"]))
                    if code_root in sys.path:
                        sys.path.remove(code_root)

    def disable(self, domain: str, *, operator: "str | None" = None) -> str:
        self._check_operator(operator)
        with self._lock(domain):
            was = self._check("disable", domain)
            rec = self.installs.get(domain)
            seq = self._event("disable", domain, was, "disabled", rec["version"],
                              rec["manifest_sha256"], operator=operator)
            with self._write_ahead(seq, domain, was, "disabled", rec["version"],
                                   rec["manifest_sha256"], operator):
                self._stop(domain)
                rec["state"] = "disabled"
                rec["event_seq"] = seq
                self.installs.put(domain, rec)
            self._status.pop(domain, None)
            return self.status(domain)

    def running(self, domain: str):
        return self._running.get(domain)

    # ---- upgrade (MANUAL only) -------------------------------------------- #
    def upgrade(self, source, *, consented_sha256: str, operator: "str | None",
                accepted: bool, consented_eula_sha256: "str | None" = None,
                acknowledged_warnings: "dict[str, str] | None" = None) -> dict:
        self._check_operator(operator, source)
        with self._operation(source):
            prompt = self._fresh("upgrade", source, consented_sha256)
            if accepted:      # rulings r27 A2
                self._check_eula(prompt, consented_eula_sha256, "upgrade")
            m = prompt.manifest
            old = self.installs.get(m.domain)
            was = old["state"]
            eula = prompt.content.eula
            # [CXC-PC-V03-CONSENT-TRIGGERS] rule (1): the gate runs ONCE, for a
            # widening, a changed EULA ([CXC-PC-V02-EULA-RECONSENT]) or a new or
            # changed capability or warning ([CXC-PC-V03-DECLARATION-CHANGE-PREDICATE])
            needs_gate = self._upgrade_gate_needed(old, m, prompt.content, prompt.runs_as)
            acks = self._check_acks(prompt, acknowledged_warnings, accepted, "upgrade",
                                    needs_gate)
            # the operator's decline wins: a declined upgrade asks the host for NO port. The
            # relaunch's port is asked after the decline branch and before the gate, so a bad
            # one is refused before the upgrade records anything
            ui_ahead = None
            if accepted and was == "enabled" and m.data.get("ui") and \
                    self.actual_level(m.data, m.domain, consented=prompt.runs_as) == "subprocess":
                ui_ahead = self._ui_args(m.domain, m.data["ui"])
            record = None
            if needs_gate:
                record = self._gate(prompt, operator, accepted, acks)  # refused: no change
            elif not accepted:
                # [CXC-PC-V03-REFUSE-ALWAYS-STOPS]: no gate ran, so the operator's own refusal governs; it
                # precedes the write-ahead append and the stop of the running plug-in
                self._decline(prompt, operator, None)
                raise OperatorDeclined(f"upgrade of '{m.domain}' {m.version} DECLINED by "
                                       "the operator; nothing changed")
            seq = self._event("upgrade", m.domain, was, "installed", m.version,
                              prompt.manifest_sha256, recorded=record, operator=operator)
            with self._write_ahead(seq, m.domain, was, "installed", m.version,
                                   prompt.manifest_sha256, operator):
                if was == "enabled":
                    self._stop(m.domain)
                path = self._place_code(source, m.domain, prompt.manifest_sha256)
                rec = dict(old, version=m.version, manifest_sha256=prompt.manifest_sha256,
                           manifest=m.data, granted=list(prompt.content.granted),
                           runs_as=prompt.runs_as, consented_runs_as=prompt.runs_as,
                           path=str(path), upgraded_at=_now(),
                           state="installed", event_seq=seq)
                if eula is not None:
                    rec["eula_sha256"] = eula.sha256
                else:                        # not merged over the old record
                    rec.pop("eula_sha256", None)
                for k in ("capabilities", "warning_digests"):   # likewise (0.3)
                    rec.pop(k, None)
                rec.update(self._declared_keys(m, prompt.content))
                self.installs.put(m.domain, rec)   # stored config is KEPT
            if was == "enabled":
                # re-validated; invalid config parks. The operator was checked above and the
                # domain lock is held, so the enable runs directly with the port assigned ahead
                self._enable(m.domain, operator, ui_args=ui_ahead)
            start = self._starts.pop(m.domain, None)
        failed = self._heard(m.domain, start)
        if failed is not None:
            raise failed
        return self.installs.get(m.domain)

    # ---- uninstall -------------------------------------------------------- #
    def _data_folder(self, domain: str) -> Path:
        d = self.host.data_dir(domain)
        if not isinstance(d, (str, os.PathLike)):
            raise PluginContractRefusal(f"REFUSED: the host's data_dir for "
                                        f"{domain!r} is {type(d).__name__}, not a path")
        return Path(d)

    def _data_preflight(self, domain: str, rec: dict, delete_data: bool) -> str:
        """[CXC-PC-V03-UNINSTALL-DATA-CHOICE] rule (4): the ``data`` value of the
        entry (``kept``, ``deleted`` or ``none``), decided BEFORE the log entry
        and any side effect. ``delete`` is refused (the whole uninstall with it,
        nothing changed), naming the folder and the reason, when the folder is a
        symlink, has a symlink among its components below the state root, is not
        strictly inside the real state root, is not a directory, or is or
        contains the install root, the config store, ``installs.json``,
        ``installs.jsonl``, ``consent.jsonl`` or this plug-in's installed code."""
        folder = self._data_folder(domain)
        if not os.path.lexists(folder):
            return "none"
        if not delete_data:
            return "kept"

        def refuse(why: str):
            raise PluginContractRefusal(
                f"uninstall REFUSED: the data folder {str(folder)!r} of {domain!r} cannot be "
                f"deleted: {why}; nothing changed")
        state_root = Path(os.path.abspath(self.host.state_root))
        lexical = Path(os.path.abspath(folder))
        try:
            rel = lexical.relative_to(state_root)
        except ValueError:
            refuse("it is not inside the host state root")
        if rel == Path("."):
            refuse("it is the host state root itself")
        walk = state_root
        for part in rel.parts:              # every component BELOW the state root
            walk = walk / part
            if os.path.islink(walk):
                refuse(f"{str(walk)!r} is a symlink")
        real, real_root = Path(os.path.realpath(folder)), Path(os.path.realpath(state_root))
        if real == real_root or real_root not in real.parents:
            refuse("its real path is not strictly inside the real state root")
        if not os.path.isdir(real):
            refuse("it is not a directory")
        # [CXC-PC-V03-RULING-DATA-DELETE-SCOPE]: the folder may not be, contain or lie
        # inside the install root, the config store or a state file, or be, contain or
        # lie inside the data folder of ANY OTHER domain the host knows
        def related(a: Path, b: Path) -> bool:
            return a == b or a in b.parents or b in a.parents
        for what, p in (("the install root", self.host.install_root),
                        ("the config store", self.configs.root),
                        ("installs.json", self.installs.path),
                        ("installs.jsonl", self.install_log.path),
                        ("consent.jsonl", self.consent.path),
                        ("this plug-in's installed code", Path(rec["path"]))):
            if related(real, Path(os.path.realpath(p))):
                refuse(f"it is, contains, or lies inside {what}")
        # the parent of every plug-in's default data folder (a folder that CONTAINS it
        # would take every plug-in's data with it, known or not)
        data_root = Path(os.path.realpath(Path(real_root) / "data"))
        if real == data_root or real in data_root.parents:
            refuse("it is, or contains, the state root's data folder (the parent of "
                   "every plug-in's data)")
        known = set(self.installs.domains()) | {e["domain"] for e in self.install_log.events()}
        for other in sorted(known - {domain}):
            try:
                od = Path(os.path.realpath(self._data_folder(other)))
            except Exception:                        # noqa: BLE001 - a hook that fails
                refuse(f"the host's data_dir for the other plug-in {other!r} cannot be "
                       "read, so the folder cannot be shown to be separate from it")
            if related(real, od):
                refuse(f"it is, contains, or lies inside the data folder of the other "
                       f"plug-in {other!r}")
        return "deleted"

    def _stage_data(self, domain: str, seq: int) -> Path:
        """[CXC-PC-V03-RULING-DATA-DELETE-ORDER] step 2: rename the data folder,
        atomically and in place, to ``<state_root>/data/.deleting-<domain>-<seq>``."""
        folder = self._data_folder(domain)
        parent = Path(self.host.state_root) / "data"
        parent.mkdir(parents=True, exist_ok=True)
        staging = parent / f".deleting-{domain}-{seq}"
        os.rename(folder, staging)
        return staging

    def uninstall(self, domain: str, *, delete_data: bool = False,
                  operator: "str | None" = None) -> dict:
        """Uninstall. (0.3) ``delete_data`` (default False: keep) also removes the
        plug-in's data folder ``Host.data_dir(domain)`` and nothing else; the
        choice is recorded as the entry's ``data`` key. No consent gate."""
        self._check_operator(operator)
        with self._lock(domain):
            was = self._check("uninstall", domain)
            rec = self.installs.get(domain)
            data = self._data_preflight(domain, rec, bool(delete_data))   # refuses first
            seq = self._event("uninstall", domain, was, "uninstalled", rec["version"],
                              rec["manifest_sha256"], operator=operator, data=data)
            staging = None
            with self._write_ahead(seq, domain, was, "uninstalled", rec["version"],
                                   rec["manifest_sha256"], operator):
                if data == "deleted":
                    # step 1 again (the folder may have changed since), then step 2: a
                    # failure here aborts with nothing else changed (the plug-in is
                    # not even stopped yet)
                    if self._data_preflight(domain, rec, True) == "deleted":
                        staging = self._stage_data(domain, seq)
                self._stop(domain)
                bus = self.host.bus()
                if bus is not None:
                    for ns, typ in Manifest(rec["manifest"]).publishes:
                        if typ == "STATE":
                            bus.publish_state(ns, None,
                                              source=f"host:{self.host.name}")  # tombstone
                target = Path(rec["path"])
                if target.exists():
                    shutil.rmtree(target)
                self._purge(rec)                 # no in-process module outlives its code
                self._loaded.pop(domain, None)
                self.configs.remove(domain)
                self._status.pop(domain, None)
                self.installs.put(domain, {"domain": domain, "state": "uninstalled",
                                           "uninstalled_at": _now(),
                                           "last_version": rec["version"],
                                           "event_seq": seq})
            if staging is not None:
                # step 4: the uninstall has already succeeded; a leftover staging
                # folder is reported by install_log_findings() as `staged-data-left`.
                # rmtree never follows a link found inside the folder.
                try:
                    shutil.rmtree(staging)
                except Exception:                    # noqa: BLE001 - reported, not raised
                    pass
            return self.installs.get(domain)

    def close(self) -> None:
        """Release this host: stop every plug-in and purge every module it
        imported in-process, so the process holds nothing of them."""
        for d in list(self._running):
            self._stop(d)
        for rec in list(self._loaded.values()):
            self._purge(rec)
        self._loaded.clear()
        RequestHost.close(self)
        end = time.monotonic() + 5                 # as long as the dispatch thread is waited for
        for teller in list(self._tellers.values()):
            teller.close(max(0.0, end - time.monotonic()))

    # ---- in-process collisions (r19) -------------------------------------- #
    def _key(self, domain: str) -> "tuple[int, str]":
        return (id(self), domain)

    def collision(self, manifest_data: dict, domain: str) -> "tuple[int, str] | None":
        """The holder of this plug-in's import package, if it is held by ANOTHER
        host, tenant or plug-in in this process; None otherwise."""
        h = _HOLDERS.get(import_package(manifest_data))
        return h if h is not None and h != self._key(domain) else None

    def actual_level(self, manifest_data: dict, domain: str,
                     consented: "str | None" = None) -> str:
        """The level this host will ACTUALLY use: its choice (>= the floor),
        never below the level consent showed, and RAISED to subprocess on an
        in-process collision. A host without subprocess support refuses."""
        level = self.host.isolation_level(manifest_data.get("isolation_floor", "inprocess"))
        if consented in ISOLATION_LEVELS and \
                ISOLATION_LEVELS.index(consented) > ISOLATION_LEVELS.index(level):
            level = consented
        if level == "inprocess":
            holder = self.collision(manifest_data, domain)
            if holder is not None:
                if "subprocess" not in self.host.isolation_levels:
                    raise PluginContractRefusal(
                        f"{domain!r} REFUSED: its import package "
                        f"{import_package(manifest_data)!r} is already loaded in this "
                        f"process by plug-in {holder[1]!r} of another host, and host "
                        f"{self.host.name!r} cannot run it at the subprocess level "
                        "([CXC-PC-RUN] inprocess-collision)")
                level = "subprocess"
        return level

    def _purge(self, rec: dict) -> None:
        """Purge a plug-in's modules ONLY if this host holds them: never another
        host's modules."""
        top = import_package(rec["manifest"])
        if _HOLDERS.get(top) != self._key(rec["domain"]):
            return
        _purge_modules(rec)
        del _HOLDERS[top]

    def has_install(self, domain: str) -> bool:
        return self.state(domain) in ("installed", "enabled", "disabled")


def _purge_modules(rec: dict) -> None:
    top = import_package(rec["manifest"])
    if top in HOST_PROVIDED_MODULES or top in sys.stdlib_module_names:
        return
    for name in [n for n in sys.modules if n == top or n.startswith(top + ".")]:
        del sys.modules[name]
    root = str(Path(rec["path"]))
    while root in sys.path:
        sys.path.remove(root)


def _link_limits(queue_limit: int, write_timeout_s: float, more: "dict[str, int]") -> dict:
    """The limits of each link, checked; a TypeError names a keyword that is no limit."""
    unknown = sorted(set(more) - {"queue_bytes", "audiences_limit"})
    if unknown:
        raise TypeError(f"PluginManager() got an unexpected keyword argument {unknown[0]!r}")
    limits = {"queue_limit": queue_limit, "queue_bytes": more.get("queue_bytes", QUEUE_BYTES),
              "write_timeout_s": write_timeout_s,
              "audiences_limit": more.get("audiences_limit", AUDIENCES_LIMIT)}
    check_limits(**limits)
    return limits


def _ui_home_problem(home: Any) -> "str | None":
    if home is None:
        return None
    if not isinstance(home, dict) or set(home) != {"host", "token"}:
        return "it is no object with exactly host and token"
    if not isinstance(home["token"], str) or not home["token"]:
        return "its token is no text, or empty"
    try:
        host = ipaddress.IPv4Address(home["host"]) if isinstance(home["host"], str) else None
    except ValueError:
        host = None
    if host is None or host.is_unspecified:
        return "its host is no IPv4 address of this computer (0.0.0.0 is all of them)"
    for why, bad in (("a loopback address", host.is_loopback),
                     ("a multicast address", host.is_multicast),
                     ("the broadcast address", host == ipaddress.IPv4Address("255.255.255.255"))):
        if bad:
            return f"its host {host} is {why}, which other devices of the home network can't open"
    return None


def _wheel_pkg(whl: Path) -> str:
    from .package import open_package
    return open_package(whl).import_package


def _unresolved(rec: dict, error: str, op: str) -> DriftRefused:
    """The refusal of ``op`` when the installed plug-in's entry does not import."""
    return DriftRefused(rec["domain"], [("run.entry", rec["manifest"]["run"]["entry"],
                                         f"<resolve: {error}>")], op=op, unresolved=error)


def _probe_drift(manifest: dict, probe: dict) -> "list[tuple[str, Any, Any]]":
    return drift_from(manifest, probe["config_schema"], probe["bus"], probe["bus_error"])


__all__ = ["UiExposureFinding", "ui_exposure_findings", "ALLOWED", "ConsentDenied", "ConsentPrompt", "MAX_ISSUED_PROMPTS", "OPERATIONS",
           "PluginManager",
           "REQUIREMENTS_V01", "STATES", "TransitionRefused", "refuse_requirements"]
