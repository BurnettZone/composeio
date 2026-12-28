"""Consent: the content (from the manifest alone), the granted set, widening,
and the consent-record store ([CXC-PC-CONSENT-CONTENT], [CXC-PC-CONSENT-RECORD],
[CXC-PC-CONSENT-WIDENING]).

The library renders consent CONTENT; the HOST decides the GATE
([CXC-PC-CONSENT-GATES]). Nothing here grants consent: a record is written only
when a host passes in a decision and who made it
([CXC-PC-RULE-CONSENT-HOST-OWNED]).

ONE DERIVATION. The consent screen's permission lines and the record's
``granted`` strings come from the same walk over the manifest, so what is
shown and what is recorded cannot drift apart.

DECLARED PERMISSIONS (r21, [CXC-PC-PERMISSIONS]) are shown and recorded here
and NOWHERE checked: no host verifies, sandboxes or tests whether a plug-in's
behaviour matches them (never-verified). This module renders them and builds
their grant strings; that is all it does with them.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .errors import ConsentRefused
from .requests import VERB
from .manifest import (
    BUS_GRANT_RE, CODE_GRANT_RE, FILESYSTEM_ACCESS, ISOLATION_LEVELS,
    NETWORK_DIRECTIONS, Manifest, check_host_name, has_line_break, is_blank, matches,
    notice_covers, parse_pin, permission_path_problem, permission_target_problem,
)

# --------------------------------------------------------------------------- #
# Granted strings ([CXC-PC-CONSENT-RECORD] granted-format).
# --------------------------------------------------------------------------- #


def bus_publish_grant(namespace: str, typ: str) -> str:
    return f"bus.publish:{namespace}:{typ}"


def bus_subscribe_grant(namespace: str, typ: str) -> str:
    return f"bus.subscribe:{namespace}:{typ}"


def code_grant(pin: str) -> str:
    """``code:<pep503-name>==<version>`` — new code to install is a permission
    ([CXC-PC-CONSENT-WIDENING] code-is-a-permission, r7), so an upgrade that
    adds or CHANGES a pin widens."""
    name, version = parse_pin(pin)
    return f"code:{name}=={version}"


NOTICE_PUBLISH_PREFIX = "notice.publish:"
NOTICE_SUBSCRIBE_PREFIX = "notice.subscribe:"
#: (0.7) the grants of request and reply, one for each entry of ``verbs``
VERB_GRANT_PREFIXES = {"answers": "verb.answer:", "asks": "verb.ask:", "watches": "verb.watch:"}
VERB_GRANT_RE = re.compile(rf"verb\.(?:answer|ask|watch):{VERB}")
NETWORK_GRANT_PREFIX = "permission.network:"
FILESYSTEM_GRANT_PREFIX = "permission.filesystem:"


def network_grant(direction: str, target: str) -> str:
    """``permission.network:<direction>:<target>`` (r21); the purpose is not
    part of the string, so rewording it alone never widens."""
    return f"{NETWORK_GRANT_PREFIX}{direction}:{target}"


def filesystem_grant(access: str, path: str) -> str:
    """``permission.filesystem:<access>:<path>`` (r21); purpose not included."""
    return f"{FILESYSTEM_GRANT_PREFIX}{access}:{path}"


def _covered(grant: str, old: "set[str]") -> bool:
    """[CXC-PC-CONSENT-WIDENING] permissions-widen: in the subset test a
    granted ``permission.filesystem:read-write:<path>`` covers
    ``permission.filesystem:read:<path>``, and (0.6) a granted entry of notices
    covers each entry that takes no notice more; every other grant covers only
    itself."""
    if grant in old:
        return True
    if grant.startswith(NOTICE_SUBSCRIBE_PREFIX):
        return any(notice_covers(g, grant) for g in old if g.startswith(NOTICE_SUBSCRIBE_PREFIX))
    read = f"{FILESYSTEM_GRANT_PREFIX}read:"
    if grant.startswith(read):
        return f"{FILESYSTEM_GRANT_PREFIX}read-write:{grant[len(read):]}" in old
    return False


@dataclass(frozen=True)
class HostPermission:
    """One permission line of a host's OWN section, as the host renders it.
    ``grant`` is the host-section granted string; it MUST start with
    ``<host>:`` (its vocabulary is the host spec's)."""

    text: str
    grant: str


#: A host's renderer for its OWN section: section JSON -> its permission lines.
HostSectionRenderer = Callable[[Any], Sequence[HostPermission]]


def _host_permissions(manifest: Manifest, host: str,
                      render_host_section: HostSectionRenderer) -> "list[HostPermission]":
    check_host_name(host)
    perms = list(render_host_section(manifest.host_section(host)))
    for p in perms:
        if not isinstance(p, HostPermission):
            raise ConsentRefused(f"host section renderer for {host!r} returned "
                                 f"{p!r}, not a HostPermission")
        prefix = f"{host}:"
        if not isinstance(p.grant, str) or not p.grant.startswith(prefix) \
                or len(p.grant) == len(prefix):
            raise ConsentRefused(f"host-section grant {p.grant!r} REFUSED: a "
                                 f"{host!r} grant must be '{prefix}<permission>'")
    return perms


def granted_set(manifest: Manifest, *, host: str,
                render_host_section: HostSectionRenderer) -> "list[str]":
    """The SORTED, DE-DUPLICATED ``granted`` list for ``manifest`` on ``host``."""
    grants = [code_grant(r) for r in manifest.data["requirements"]]
    grants += [bus_publish_grant(ns, t) for ns, t in manifest.publishes]
    grants += [bus_subscribe_grant(ns, t) for ns, t in manifest.subscribes]
    grants += [NOTICE_PUBLISH_PREFIX + kind for kind in manifest.notice_publishes]
    grants += [NOTICE_SUBSCRIBE_PREFIX + entry for entry in manifest.notice_subscribes]
    grants += [prefix + verb for key, prefix in VERB_GRANT_PREFIXES.items()
               for verb in manifest.verbs(key)]
    grants += [grant for _, _, grant in manifest.page_grants]
    grants += [network_grant(d, t) for d, t, _ in manifest.network_permissions]
    grants += [filesystem_grant(a, p) for a, p, _ in manifest.filesystem_permissions]
    grants += [p.grant for p in _host_permissions(manifest, host, render_host_section)]
    return sorted(set(grants))


def widens(old_granted: Iterable[str], new_granted: Iterable[str]) -> bool:
    """An upgrade WIDENS iff the new set is NOT a subset of the old one
    ([CXC-PC-CONSENT-WIDENING] widening-definition), where a filesystem
    ``read-write`` grant covers ``read`` on the same path (permissions-widen)."""
    old = set(old_granted)
    return not all(_covered(g, old) for g in set(new_granted))


def level_drops(old_runs_as: "str | None", new_runs_as: str) -> bool:
    """True iff the host's ACTUAL isolation level would DROP (subprocess ->
    inprocess). [CXC-PC-CONSENT-WIDENING] widening-definition (r12): lowering
    ``isolation_floor`` widens exactly when the "runs as" level drops; raising
    it never widens."""
    if old_runs_as is None:
        return False
    return ISOLATION_LEVELS.index(new_runs_as) < ISOLATION_LEVELS.index(old_runs_as)


def upgrade_widens(old_granted: Iterable[str], new_granted: Iterable[str],
                   old_runs_as: "str | None", new_runs_as: str) -> bool:
    """The FULL widening rule: the granted set is not a subset of the old one,
    OR the actual "runs as" level drops."""
    return widens(old_granted, new_granted) or level_drops(old_runs_as, new_runs_as)


def declarations_change(old: "dict | None", new: "dict | None") -> bool:
    """[CXC-PC-V03-DECLARATION-CHANGE-PREDICATE]: True iff an upgrade ADDS or
    CHANGES a capability token or a warning. ``old`` and ``new`` are mappings
    with the two keys ``capabilities`` (tokens) and ``warning_digests`` (a map
    from acknowledgement key to the sha256 of that warning's text); an absent
    key or a None side reads as empty. A removed token or warning, and a changed
    ``title`` alone, never make it true."""
    o, n = old or {}, new or {}
    old_caps = set(o.get("capabilities") or ())
    old_digests = dict(o.get("warning_digests") or {})
    if any(tok not in old_caps for tok in (n.get("capabilities") or ())):
        return True
    return any(old_digests.get(k) != d for k, d in (n.get("warning_digests") or {}).items())


def _ui_key(ui: "dict | None") -> "tuple | None":
    """The comparable form of a ``ui`` object: None when absent; else the
    ``port_arg`` token sequence and the two path strings (None when absent)."""
    if ui is None:
        return None
    pa = ui.get("port_arg")
    toks = (re.findall(r"[^ \t]+", pa) if isinstance(pa, str)
            else list(pa) if isinstance(pa, list) else pa)
    return (tuple(toks) if isinstance(toks, list) else toks,
            ui.get("ui_path"), ui.get("health_path"))


def ui_changes(old: "dict | None", new: "dict | None") -> bool:
    """[CXC-PC-V05-UI-EXPOSURE] rule (3): True iff the installed record's ``ui`` and
    the new manifest's ``ui`` differ, an absent ``ui`` being none; ``port_arg``
    differs when the token sequences differ, the two paths when the strings differ."""
    return _ui_key(old) != _ui_key(new)


def added_grants(old_granted: Iterable[str], new_granted: Iterable[str]) -> "list[str]":
    """What the new set adds over the old one, sorted (the same covering
    reading as :func:`widens`, so what is marked added is what widens)."""
    old = set(old_granted)
    return sorted(g for g in set(new_granted) if not _covered(g, old))


# --------------------------------------------------------------------------- #
# Consent content ([CXC-PC-CONSENT-CONTENT]).
# --------------------------------------------------------------------------- #
ABSENT = "(absent — not declared in the manifest)"
NONE_DECLARED = "(none)"
#: [CXC-PC-CONSENT-CONTENT] dialog-title (r21): HoP's words; one space between
#: name and version, TWO spaces before "Manifest"
DIALOG_TITLE_SUFFIX = "  Manifest: Declared by its Developer"
#: [CXC-PC-CONSENT-CONTENT] permission-lines (r21): ONE heading, shown once and
#: only when at least one permission is declared
PERMISSIONS_HEADING = "Declared by the plug-in; not checked"


def dialog_title(manifest: Manifest) -> str:
    """``<name> <version>  Manifest: Declared by its Developer``, from the
    manifest's ``name`` and ``version``."""
    return f"{manifest.data['name']} {manifest.version}{DIALOG_TITLE_SUFFIX}"


@dataclass(frozen=True)
class ConsentLine:
    """One line of the consent screen. ``grant`` is the granted string this
    line consents to, if any; ``added`` marks a grant the previous consent did
    not hold (the re-consent screen highlights it)."""

    label: str
    value: str
    grant: "str | None" = None
    added: bool = False
    #: "field" (``label: value``), "heading" (the permissions heading, shown
    #: as its value alone), "permission" (one declared permission, shown as
    #: its value alone, in the permission-lines format) or (0.3) "advisory"
    #: (one grant-bearing config advisory, shown as its value alone)
    kind: str = "field"

    def text(self) -> str:
        mark = "[ADDED] " if self.added else ""
        if self.kind == "field":
            return f"{mark}{self.label}: {self.value}"
        return f"{mark}{self.value}"


#: [CXC-PC-V02-EULA-DISPLAY] the EULA block's heading and hash line (0.2)
EULA_HEADING = "License agreement (EULA) declared by the plug-in"
EULA_CHANGED = "EULA changed"
#: [CXC-PC-CONSENT-CONTENT] license-line (0.2)
LICENSE_SUFFIX = " (declared by the plug-in; not verified)"


@dataclass(frozen=True)
class ConsentEula:
    """A declared EULA in the consent content ([CXC-PC-V02-EULA-DISPLAY]):
    ``text`` is the file's bytes decoded as UTF-8 with NO change, ``sha256``
    the digest of those exact bytes."""

    path: str
    text: str
    sha256: str


#: [CXC-PC-V03-CAPABILITIES] rule (5): the capabilities line's suffix
CAPABILITIES_SUFFIX = " (declared by the plug-in; not verified)"
#: [CXC-PC-V03-WARNINGS] rule (6) and [CXC-PC-V03-HOST-POLICY-HOOK] rule (3)
WARNING_LABEL_PLUGIN = "declared by the plug-in; not verified"
WARNING_LABEL_HOST = "required by this host"
#: [CXC-PC-V03-GRANT-FREE-CONFIG] rule (3): the advisory line, "<pointer>" filled in
ADVISORY_LINE = "config field {pointer} looks grant-bearing (structural check; not verified)"
WARNING_SOURCES = ("plugin", "host")


def warning_sha256(text: str) -> str:
    """The lowercase hex sha256 of a warning's ``text`` as UTF-8, exactly as
    declared ([CXC-PC-V03-WARNING-ACK] rule (3))."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConsentWarning:
    """One warning on the consent page. ``source`` is ``plugin`` or ``host``;
    its acknowledgement key is ``<source>:<id>`` ([CXC-PC-V03-WARNING-ACK])."""

    source: str
    id: str
    title: str
    text: str

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    @property
    def sha256(self) -> str:
        return warning_sha256(self.text)

    @property
    def label(self) -> str:
        return WARNING_LABEL_HOST if self.source == "host" else WARNING_LABEL_PLUGIN

    def heading(self) -> str:
        return f"Warning: {self.title} ({self.label})"


@dataclass(frozen=True)
class ConsentContent:
    domain: str
    version: str
    host: str
    runs_as: str
    lines: "tuple[ConsentLine, ...]"
    granted: "tuple[str, ...]"
    #: grants absent from ``previous_granted`` (empty when none was given)
    added: "tuple[str, ...]" = field(default=())
    #: True iff ``previous_granted`` was given and the new set widens it
    widens: bool = False
    #: the dialog title ([CXC-PC-CONSENT-CONTENT] dialog-title, r21)
    title: str = ""
    #: (0.2) the declared EULA, or None ([CXC-PC-V02-EULA-DISPLAY])
    eula: "ConsentEula | None" = None
    #: (0.2) True iff this upgrade's EULA differs from the consented one
    #: ([CXC-PC-V02-EULA-RECONSENT] screen)
    eula_changed: bool = False
    #: (0.3) the declared capability tokens ([CXC-PC-V03-CAPABILITIES]); also
    #: shown as one line in ``lines``
    capabilities: "tuple[str, ...]" = field(default=())
    #: (0.3) every warning shown, the plug-in's first (in declared order) and
    #: then the host's ([CXC-PC-V03-WARNING-ACK]); empty for a 0.2 manifest
    warnings: "tuple[ConsentWarning, ...]" = field(default=())

    def text(self) -> str:
        """The title, then the manifest summary below it, one line each; then,
        when a EULA is declared, its block: the heading, the text exactly as in
        the file, and the hash line ([CXC-PC-V02-EULA-DISPLAY]); then (0.3)
        each warning, the plug-in's then the host's, in order."""
        out = "\n".join([self.title] + [line.text() for line in self.lines])
        if self.eula is not None:
            changed = f"[ADDED] {EULA_CHANGED}\n" if self.eula_changed else ""
            out += (f"\n{changed}{EULA_HEADING}:\n{self.eula.text}"
                    f"\nEULA sha256: {self.eula.sha256}")
        for w in self.warnings:
            out += f"\n{w.heading()}\n{w.text}"
        return out


def eula_text_shown(rendered: str, prompt: Any) -> bool:
    """[CXC-PC-V02-EULA-HOST-OBLIGATION] conformance-helper: True only if
    ``prompt.content.eula.text`` occurs in ``rendered`` as ONE contiguous,
    unaltered substring, after HTML unescaping when ``rendered`` is an HTML
    document. A truncated, summarised or re-flowed text gives False; so does a
    prompt that declares no EULA (there is nothing to show)."""
    eula = getattr(getattr(prompt, "content", None), "eula", None)
    if eula is None or not isinstance(rendered, str):
        return False
    head = rendered.lstrip()[:15].lower()
    if head.startswith("<!doctype html") or head.startswith("<html"):
        rendered = html.unescape(rendered)
    return eula.text in rendered


def _check_runs_as(manifest: Manifest, runs_as: str) -> None:
    """``runs_as`` must be a known isolation level, and not below the
    manifest's ``isolation_floor``."""
    if runs_as not in ISOLATION_LEVELS:
        raise ConsentRefused(f"runs_as {runs_as!r} REFUSED: must be one of "
                             f"{list(ISOLATION_LEVELS)}")
    floor = manifest.isolation_floor
    if ISOLATION_LEVELS.index(runs_as) < ISOLATION_LEVELS.index(floor):
        raise ConsentRefused(f"runs_as {runs_as!r} REFUSED: below the plug-in's "
                             f"isolation floor {floor!r}")


def _line(prev: "set[str] | None", label: str, value: str, grant: "str | None" = None,
          kind: str = "field") -> ConsentLine:
    """One consent line. ``prev`` is the previously granted set, None on a
    first install; the line is ``added`` when it carries a grant that ``prev``
    does not cover."""
    return ConsentLine(label, value, grant,
                       added=bool(grant and prev is not None and not _covered(grant, prev)),
                       kind=kind)


def _code_owners_line(prev: "set[str] | None", data: dict) -> ConsentLine:
    owners = data.get("codeowners")
    if owners is None:
        return _line(prev, "code owners", ABSENT)
    if not owners:
        return _line(prev, "code owners", NONE_DECLARED)
    return _line(prev, "code owners", ", ".join(owners)
                 + " (as declared by the package; not a verified publisher identity)")


def _runs_as_line(prev: "set[str] | None", previous_runs_as: "str | None",
                  runs_as: str) -> ConsentLine:
    """The "runs as" line, marked ``added`` when a re-consent would run the
    plug-in with LESS isolation than before."""
    dropped = prev is not None and level_drops(previous_runs_as, runs_as)
    return ConsentLine("runs as", runs_as if not dropped else
                       f"{runs_as} (was {previous_runs_as}: LESS isolation than before)",
                       None, added=dropped)


def _code_lines(prev: "set[str] | None", data: dict) -> "list[ConsentLine]":
    reqs = data["requirements"]
    if not reqs:
        return [_line(prev, "code this installs", NONE_DECLARED)]
    return [_line(prev, "code this installs", r, code_grant(r)) for r in reqs]


def _bus_lines(prev: "set[str] | None", manifest: Manifest) -> "list[ConsentLine]":
    if "bus" not in manifest.data:
        return [_line(prev, "publishes", ABSENT + " — no bus needed"),
                _line(prev, "subscribes", ABSENT + " — no bus needed")]
    out = []
    if not manifest.publishes:
        out.append(_line(prev, "publishes", NONE_DECLARED))
    out.extend(_line(prev, "publishes", f"{ns} {t}", bus_publish_grant(ns, t))
               for ns, t in manifest.publishes)
    if not manifest.subscribes:
        out.append(_line(prev, "subscribes", NONE_DECLARED))
    out.extend(_line(prev, "subscribes", f"{ns} {t}", bus_subscribe_grant(ns, t))
               for ns, t in manifest.subscribes)
    return out


NOTICE_WAKES = "; a notice can wake an idle agent"
NOTICE_INPROCESS_SUFFIX = " (it runs inside the host, which can't hold it to this)"


def _notice_reads(entry: str) -> str:
    """What the consent screen says of an entry of ``notices.subscribes``."""
    audience, kind = [*entry.split("/"), "*"][1:3]
    which = "" if kind == "*" else f'"{kind}" '
    if audience == "*":
        return f"reads all {which}notices meant for you or for any agent, with their text"
    whom = "you" if audience == "operator" else audience
    return f"reads the {which}notices meant for {whom}"


def _notice_lines(prev: "set[str] | None", manifest: Manifest,
                  runs_as: str) -> "list[ConsentLine]":
    """(0.6) One line for each kind sent and each entry read; nothing for none."""
    end = NOTICE_INPROCESS_SUFFIX if runs_as == "inprocess" else ""
    out = [_line(prev, "notices", f'sends "{kind}" notices to you and to any agent, in its own '
                 f"words{NOTICE_WAKES}{end}", NOTICE_PUBLISH_PREFIX + kind)
           for kind in manifest.notice_publishes]
    return out + [_line(prev, "notices", _notice_reads(entry) + end,
                        NOTICE_SUBSCRIBE_PREFIX + entry) for entry in manifest.notice_subscribes]


#: (0.7) CFG-REQREP-CONSENT-LINES: what the consent screen says of each entry of ``verbs``
VERB_LINES = {
    "answers": 'answers "{}" requests from other plug-ins and from agents, and acts on them',
    "asks": 'asks for "{}", which the plug-in that answers it acts on',
    "watches": 'reads the requests for "{}", which other plug-ins and agents send, and does not '
               "answer them",
}


def _verb_lines(prev: "set[str] | None", manifest: Manifest,
                runs_as: str) -> "list[ConsentLine]":
    """(0.7) One line, labelled ``verbs``, for each entry answered, asked and watched."""
    end = NOTICE_INPROCESS_SUFFIX if runs_as == "inprocess" else ""
    return [_line(prev, "verbs", VERB_LINES[key].format(verb) + end, prefix + verb)
            for key, prefix in VERB_GRANT_PREFIXES.items() for verb in manifest.verbs(key)]


def without_waking(content: "ConsentContent") -> "ConsentContent":
    """(0.6) ``content`` for a host whose notices from plug-ins never wake an agent."""
    return replace(content, lines=tuple(
        replace(ln, value=ln.value.replace(NOTICE_WAKES, "")) if ln.label == "notices" else ln
        for ln in content.lines))


def _permission_lines(prev: "set[str] | None", manifest: Manifest) -> "list[ConsentLine]":
    """The declared permissions under their one heading; nothing at all when
    none is declared."""
    net, fs = manifest.network_permissions, manifest.filesystem_permissions
    out = []
    if net or fs:
        out.append(_line(prev, "permissions", PERMISSIONS_HEADING, kind="heading"))
        out.extend(_line(prev, "permission", f"{d} {t}: {why}", network_grant(d, t),
                         "permission")
                   for d, t, why in net)
        out.extend(_line(prev, "permission", f"{a} {p}: {why}", filesystem_grant(a, p),
                         "permission")
                   for a, p, why in fs)
    return out


def _host_lines(prev: "set[str] | None", manifest: Manifest, host: str,
                render_host_section: HostSectionRenderer) -> "list[ConsentLine]":
    """The lines of THIS host's own section, as the host renders them."""
    perms = _host_permissions(manifest, host, render_host_section)
    label = f"{host} permissions"
    if not perms:
        return [_line(prev, label, NONE_DECLARED)]
    return [_line(prev, label, p.text, p.grant) for p in perms]


def _ui_line(manifest: Manifest) -> ConsentLine:
    ui = manifest.ui
    return ConsentLine("ui", "none declared" if ui is None else "; ".join(
        f"{k}: {json.dumps(ui[k])}" if k in ui else f"{k}: none declared"
        for k in ("port_arg", "ui_path", "health_path")))


def _declaration_lines(manifest: Manifest, caps: "tuple[str, ...]",
                       ui_exposure: str) -> "list[ConsentLine]":
    # (0.3) the capabilities line, then one advisory line each, after the
    # permission lines and before the EULA block; nothing at all for a manifest
    # that declares none, so a 0.2 manifest renders as under 0.2
    out = []
    if caps:
        out.append(ConsentLine("capabilities", ", ".join(caps) + CAPABILITIES_SUFFIX))
    if ui_exposure == "beyond-loopback":     # (0.5) [CXC-PC-V05-UI-EXPOSURE] rule (5)
        out.append(_ui_line(manifest))
    out.extend(ConsentLine("advisory", ADVISORY_LINE.format(pointer=a.field), kind="advisory")
               for a in manifest.advisories)
    return out


def _consent_warnings(manifest: Manifest,
                      host_warnings: "Iterable[dict] | None") -> "tuple[ConsentWarning, ...]":
    """Every warning shown: the plug-in's in declared order, then the host's."""
    warnings = tuple(ConsentWarning("plugin", w["id"], w["title"], w["text"])
                     for w in manifest.warnings)
    warnings += tuple(ConsentWarning("host", w["id"], w["title"], w["text"])
                      for w in (host_warnings or ()))
    return warnings


def render_consent(manifest: Manifest, *, host: str, runs_as: str,
                   render_host_section: HostSectionRenderer,
                   previous_granted: "Iterable[str] | None" = None,
                   previous_runs_as: "str | None" = None,
                   eula: "ConsentEula | None" = None,
                   eula_changed: bool = False,
                   host_warnings: "Iterable[dict] | None" = None,
                   ui_exposure: str = "loopback") -> ConsentContent:
    """Render the consent content from the manifest ALONE.

    ``runs_as`` is the ACTUAL isolation level the host will use; it may not be
    below the manifest's ``isolation_floor``. ``render_host_section`` renders
    THIS host's own section. With ``previous_granted`` (an upgrade), lines whose
    grant is new are marked ``added`` and ``widens`` is computed. ``eula`` is
    the declared EULA as the package reader read it (0.2); ``eula_changed``
    marks it as changed on a re-consent screen.

    Makes no network call and imports nothing from the plug-in.
    """
    if not isinstance(manifest, Manifest):
        raise TypeError("render_consent takes a validated Manifest")
    _check_runs_as(manifest, runs_as)
    data = manifest.data
    prev = None if previous_granted is None else set(previous_granted)

    out: list[ConsentLine] = [
        _line(prev, "name", data["name"]),
        _line(prev, "version", data["version"]),
        _line(prev, "description", data["description"]),
        _code_owners_line(prev, data),
        _line(prev, "documentation", data["documentation"]),
    ]
    if "license" in data:      # 0.2 license-line: no line at all when not declared
        out.append(_line(prev, "license", data["license"] + LICENSE_SUFFIX))
    out.append(_line(prev, "run form", data["run"]["form"]))
    out.append(_runs_as_line(prev, previous_runs_as, runs_as))
    out += _code_lines(prev, data)
    out += _bus_lines(prev, manifest)
    out += _notice_lines(prev, manifest, runs_as)
    out += _verb_lines(prev, manifest, runs_as)
    out += [_line(prev, *page) for page in manifest.page_grants]
    out += _permission_lines(prev, manifest)
    out += _host_lines(prev, manifest, host, render_host_section)
    caps = manifest.capabilities
    out += _declaration_lines(manifest, caps, ui_exposure)
    warnings = _consent_warnings(manifest, host_warnings)

    granted = sorted({ln.grant for ln in out if ln.grant})
    added = tuple(added_grants(prev, granted)) if prev is not None else ()
    return ConsentContent(
        domain=manifest.domain, version=manifest.version, host=host,
        runs_as=runs_as, lines=tuple(out), granted=tuple(granted), added=added,
        widens=prev is not None and upgrade_widens(prev, granted, previous_runs_as, runs_as),
        title=dialog_title(manifest), eula=eula, eula_changed=bool(eula and eula_changed),
        capabilities=caps, warnings=warnings)


# --------------------------------------------------------------------------- #
# The consent record and its store ([CXC-PC-CONSENT-RECORD]).
# --------------------------------------------------------------------------- #
DECISIONS = ("granted", "refused")
RECORD_KEYS = ("domain", "version", "manifest_sha256", "granted", "decided_by",
               "decided_at", "host", "decision")
#: (0.2) [CXC-PC-CONSENT-RECORD] optional-keys: present only for a manifest that
#: declares ``eula``, never null
OPTIONAL_RECORD_KEYS = ("eula_sha256", "acknowledged_warnings", "ui_exposure")
#: (0.3) [CXC-PC-V03-WARNING-ACK] rule (4): an acknowledged warning's key
#: ``<source>:<id>`` and its keys inside the record's list
_ACK_KEY_RE = re.compile(r"(?:plugin|host):[a-z][a-z0-9_-]{0,63}")
ACK_ENTRY_KEYS = ("id", "sha256")


def acknowledged_problem(value: object) -> "str | None":
    """The problem with an ``acknowledged_warnings`` value as it appears in a
    record line (a list of ``{id, sha256}`` objects sorted by ``id``), or None."""
    if not isinstance(value, list) or not value:
        return f"acknowledged_warnings must be a non-empty list, never null (got {value!r})"
    ids = []
    for i, e in enumerate(value):
        if not isinstance(e, dict) or set(e) != set(ACK_ENTRY_KEYS):
            return (f"acknowledged_warnings[{i}] must be an object with exactly the keys "
                    f"{list(ACK_ENTRY_KEYS)} (got {e!r})")
        if not isinstance(e["id"], str) or _ACK_KEY_RE.fullmatch(e["id"]) is None:
            return (f"acknowledged_warnings[{i}].id {e['id']!r} must be '<source>:<id>' "
                    "with source plugin or host")
        if not isinstance(e["sha256"], str) or _SHA_RE.fullmatch(e["sha256"]) is None:
            return (f"acknowledged_warnings[{i}].sha256 for {e['id']} must be 64 lowercase "
                    f"hex characters (got {e['sha256']!r})")
        ids.append(e["id"])
    if ids != sorted(set(ids)):
        return "acknowledged_warnings must be sorted by id, with no id repeated"
    return None

_SHA_RE = re.compile(r"[0-9a-f]{64}")


#: every text field of a record ([CXC-PC-CONSENT-RECORD] granted-format-r9)
RECORD_TEXT_FIELDS = ("domain", "version", "manifest_sha256", "decided_by",
                      "decided_at", "host", "decision")


def text_field_problem(name: str, value: object) -> "str | None":
    """r9: a record text field obeys BOTH the N3 blank rule and the one-line
    rule, so no record can carry a forged second line."""
    if not isinstance(value, str):
        return f"{name} must be a string (got {value!r})"
    if is_blank(value):
        return f"{name} must be a non-empty string (got {value!r})"
    if has_line_break(value):
        return (f"{name} must be ONE line (got {value!r}: it holds a line or "
                f"paragraph separator, which could forge a line in the audit trail)")
    return None


def _notice_grant_ok(grant: str) -> bool:
    prefix, _, what = grant.partition(":")
    rule = {NOTICE_PUBLISH_PREFIX: "notice_kind",
            NOTICE_SUBSCRIBE_PREFIX: "notice_entry"}.get(prefix + ":")
    return rule is not None and matches(rule, what)


def grant_problem(grant: object, host: str) -> "str | None":
    """r9/r21: a granted string is exactly one of bus.publish:<namespace>:<TYPE>,
    bus.subscribe:<namespace>:<TYPE>, code:<pep503-name>==<version>,
    permission.network:<direction>:<target>, permission.filesystem:<access>:<path>,
    (0.6) notice.publish:<kind>, notice.subscribe:<entry>, ui.tab, ui.home_network,
    or ``<host>:<permission>`` for THIS record's host."""
    p = text_field_problem("granted entry", grant)
    if p is not None:
        return p
    assert isinstance(grant, str)
    if grant.startswith("bus."):
        ok = BUS_GRANT_RE.fullmatch(grant) is not None
    elif grant.startswith("code:"):
        ok = CODE_GRANT_RE.fullmatch(grant) is not None
    elif grant.startswith(("notice.", "ui.")):
        ok = grant in ("ui.tab", "ui.home_network") or _notice_grant_ok(grant)
    elif grant.startswith("verb."):
        ok = VERB_GRANT_RE.fullmatch(grant) is not None
    elif grant.startswith(NETWORK_GRANT_PREFIX):
        direction, sep, target = grant[len(NETWORK_GRANT_PREFIX):].partition(":")
        ok = bool(sep) and direction in NETWORK_DIRECTIONS \
            and permission_target_problem(target) is None
    elif grant.startswith(FILESYSTEM_GRANT_PREFIX):
        access, sep, path = grant[len(FILESYSTEM_GRANT_PREFIX):].partition(":")
        ok = bool(sep) and access in FILESYSTEM_ACCESS \
            and permission_path_problem(path) is None
    elif grant.startswith("permission."):
        ok = False
    else:
        prefix = f"{host}:"
        ok = isinstance(host, str) and grant.startswith(prefix) and len(grant) > len(prefix)
    if not ok:
        return (f"granted entry {grant!r} is not one of the r9 forms "
                f"(bus.publish:<namespace>:<TYPE>, bus.subscribe:<namespace>:<TYPE>, "
                f"code:<pep503-name>==<version>, permission.network:<direction>:<target>, "
                f"permission.filesystem:<access>:<path>, notice.publish:<kind>, "
                f"notice.subscribe:<entry>, ui.tab, ui.home_network, verb.answer:<verb>, "
                f"verb.ask:<verb>, verb.watch:<verb>, {host}:<permission>)")
    return None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ConsentRecord:
    domain: str
    version: str
    manifest_sha256: str
    granted: "tuple[str, ...]"
    decided_by: str
    decided_at: str
    host: str
    decision: str
    #: (0.2) the sha256 of the EULA the operator was shown; None = no EULA
    #: declared (the key is then OMITTED from the JSON, never null)
    eula_sha256: "str | None" = None
    #: (0.3) the warnings the operator acknowledged, as (key, sha256) pairs
    #: sorted by key ([CXC-PC-V03-WARNING-ACK] rule (4)); None = none (the key
    #: is then OMITTED from the JSON, never null or empty)
    acknowledged_warnings: "tuple[tuple[str, str], ...] | None" = None
    #: (0.5) [CXC-PC-V05-UI-EXPOSURE]: "beyond-loopback" when the host that took this
    #: decision exposed plug-in UIs beyond loopback; None = the key is OMITTED
    ui_exposure: "str | None" = None

    def __post_init__(self) -> None:
        problems = []
        if self.ui_exposure is not None and self.ui_exposure != "beyond-loopback":
            problems.append(f"ui_exposure must be 'beyond-loopback' when present, never null "
                            f"(got {self.ui_exposure!r})")
        if self.acknowledged_warnings is not None:
            p = acknowledged_problem([{"id": k, "sha256": s} for k, s in
                                      self.acknowledged_warnings]
                                     if isinstance(self.acknowledged_warnings, tuple)
                                     and all(isinstance(x, tuple) and len(x) == 2
                                             for x in self.acknowledged_warnings)
                                     else self.acknowledged_warnings)
            if p is not None:
                problems.append(p)
            elif self.decision != "granted":
                problems.append("acknowledged_warnings is only on a granted record")
        if self.eula_sha256 is not None and (not isinstance(self.eula_sha256, str)
                                             or _SHA_RE.fullmatch(self.eula_sha256) is None):
            problems.append(f"eula_sha256 must be 64 lowercase hex characters "
                            f"(got {self.eula_sha256!r})")
        for k in RECORD_TEXT_FIELDS:
            p = text_field_problem(k, getattr(self, k))
            if p is not None:
                problems.append(p)
        if not isinstance(self.manifest_sha256, str) or \
                _SHA_RE.fullmatch(self.manifest_sha256) is None:
            problems.append(f"manifest_sha256 must be 64 lowercase hex characters "
                            f"(got {self.manifest_sha256!r})")
        if isinstance(self.host, str) and not has_line_break(self.host) \
                and not is_blank(self.host) and not matches("host_name", self.host):
            problems.append(f"host {self.host!r} breaks the host-name rule "
                            "(^[a-z][a-z0-9_]*$, never 'bus', 'code' or 'permission')")
        if self.decision not in DECISIONS:
            problems.append(f"decision must be one of {list(DECISIONS)} "
                            f"(got {self.decision!r})")
        g = self.granted
        if not isinstance(g, tuple) or not all(isinstance(s, str) for s in g):
            problems.append(f"granted must be a tuple of strings (got {g!r})")
        else:
            if list(g) != sorted(set(g)):
                problems.append("granted must be sorted and de-duplicated")
            for entry in g:
                p = grant_problem(entry, self.host)
                if p is not None:
                    problems.append(p)
        if problems:
            raise ConsentRefused("consent record REFUSED: " + "; ".join(problems))

    def to_json(self) -> dict:
        d = {k: getattr(self, k) for k in RECORD_KEYS}
        d["granted"] = list(self.granted)
        if self.eula_sha256 is not None:
            d["eula_sha256"] = self.eula_sha256
        if self.ui_exposure is not None:
            d["ui_exposure"] = self.ui_exposure
        if self.acknowledged_warnings is not None:
            d["acknowledged_warnings"] = [{"id": k, "sha256": s}
                                          for k, s in self.acknowledged_warnings]
        return d

    @classmethod
    def from_json(cls, d: Any) -> "ConsentRecord":
        keys = set(d) if isinstance(d, dict) else None
        if keys is None or not set(RECORD_KEYS) <= keys \
                or not keys <= set(RECORD_KEYS) | set(OPTIONAL_RECORD_KEYS):
            got = sorted(d) if isinstance(d, dict) else type(d).__name__
            extra = sorted(keys - set(RECORD_KEYS) - set(OPTIONAL_RECORD_KEYS)) if keys else []
            raise ConsentRefused(f"consent record REFUSED: keys must be exactly "
                                 f"{list(RECORD_KEYS)}, plus optionally "
                                 f"{list(OPTIONAL_RECORD_KEYS)} (got {got}"
                                 + (f"; unknown key(s) {extra}" if extra else "") + ")")
        if "eula_sha256" in d and (not isinstance(d["eula_sha256"], str)
                                   or _SHA_RE.fullmatch(d["eula_sha256"]) is None):
            raise ConsentRefused(f"consent record REFUSED: eula_sha256 must be 64 lowercase "
                                 f"hex characters when present, never null "
                                 f"(got {d['eula_sha256']!r})")
        if "ui_exposure" in d and d["ui_exposure"] != "beyond-loopback":
            raise ConsentRefused(f"consent record REFUSED: ui_exposure must be exactly "
                                 f"'beyond-loopback' when present, never null "
                                 f"(got {d['ui_exposure']!r})")
        extra = {}
        if "acknowledged_warnings" in d:
            p = acknowledged_problem(d["acknowledged_warnings"])
            if p is not None:
                raise ConsentRefused(f"consent record REFUSED: {p}")
            extra["acknowledged_warnings"] = tuple(
                (e["id"], e["sha256"]) for e in d["acknowledged_warnings"])
        g = d["granted"]
        return cls(**{**d, "granted": tuple(g) if isinstance(g, list) else g, **extra})


def make_record(*, manifest: Manifest, manifest_sha256: str, granted: Iterable[str],
                decided_by: str, host: str, decision: str,
                clock: Callable[[], datetime] = utc_now,
                eula_sha256: "str | None" = None,
                acknowledged_warnings: "Iterable[tuple[str, str]] | None" = None,
                ui_exposure: "str | None" = None) -> ConsentRecord:
    """Build a record; ``decided_at`` is taken from ``clock`` (UTC, ISO 8601)."""
    now = clock()
    if now.tzinfo is None:
        raise ConsentRefused("consent record REFUSED: the clock returned a naive "
                             "datetime; decided_at must be timezone-aware")
    decided_at = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return ConsentRecord(
        domain=manifest.domain, version=manifest.version,
        manifest_sha256=manifest_sha256, granted=tuple(sorted(set(granted))),
        decided_by=decided_by, decided_at=decided_at, host=host, decision=decision,
        eula_sha256=eula_sha256,
        acknowledged_warnings=(tuple(sorted(acknowledged_warnings))
                               if acknowledged_warnings else None),
        ui_exposure=ui_exposure)


def consent_line(record: ConsentRecord) -> str:
    """The record as ``consent.jsonl`` writes it, without the line feed."""
    return json.dumps(record.to_json(), sort_keys=True, ensure_ascii=False)


def consent_id(record: ConsentRecord) -> str:
    """[CXC-PC-V03-RULING-CONSENT-ID]: the lowercase hex sha256 of the record's
    line as written to ``consent.jsonl`` (UTF-8, no trailing line feed)."""
    return hashlib.sha256(consent_line(record).encode("utf-8")).hexdigest()


class ConsentStore:
    """An append-only JSON-lines file of consent records, in a host-managed
    location. There is NO delete or rewrite operation: a record outlives the
    plug-in's uninstall ([CXC-PC-CONSENT-RECORD] rule), and refusals are kept
    as well as grants."""

    def __init__(self, path: "str | os.PathLike[str]"):
        self.path = Path(path)

    def append(self, record: ConsentRecord) -> None:
        if not isinstance(record, ConsentRecord):
            raise TypeError("ConsentStore.append takes a ConsentRecord")
        line = (consent_line(record) + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def records(self, *, domain: "str | None" = None) -> "list[ConsentRecord]":
        if not self.path.exists():
            return []
        out = []
        with self.path.open("r", encoding="utf-8") as fh:
            for n, raw in enumerate(fh, start=1):
                if not raw.strip():
                    continue
                try:
                    rec = ConsentRecord.from_json(json.loads(raw))
                except (ValueError, ConsentRefused) as exc:
                    raise ConsentRefused(f"consent store {self.path} line {n} is "
                                         f"unreadable: {exc}") from exc
                if domain is None or rec.domain == domain:
                    out.append(rec)
        return out


__all__ = [
    "DIALOG_TITLE_SUFFIX", "FILESYSTEM_GRANT_PREFIX", "NETWORK_GRANT_PREFIX",
    "PERMISSIONS_HEADING", "dialog_title", "filesystem_grant", "network_grant",
    "ConsentEula", "EULA_CHANGED", "EULA_HEADING", "LICENSE_SUFFIX", "OPTIONAL_RECORD_KEYS",
    "ConsentWarning", "WARNING_SOURCES", "acknowledged_problem", "consent_id", "consent_line",
    "declarations_change", "warning_sha256", "ADVISORY_LINE", "CAPABILITIES_SUFFIX",
    "eula_text_shown",
    "ABSENT", "ConsentContent", "ConsentLine", "ConsentRecord", "ConsentStore",
    "DECISIONS", "HostPermission", "HostSectionRenderer", "NONE_DECLARED",
    "RECORD_KEYS", "RECORD_TEXT_FIELDS", "added_grants", "ui_changes", "bus_publish_grant", "bus_subscribe_grant",
    "code_grant",
    "grant_problem", "granted_set", "level_drops", "upgrade_widens", "make_record", "render_consent", "text_field_problem", "utc_now", "widens",
]
