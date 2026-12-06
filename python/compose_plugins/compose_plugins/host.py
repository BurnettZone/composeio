"""The ``Host`` protocol each host implements ([CXC-PC-LIBRARY-CONTENTS]).

Members: the consent GATE, the AUTH hook ([CXC-PC-UI-HOST-HOOKS]), the install
root, the chosen isolation level (>= the plug-in's floor,
[CXC-PC-HOST-ISOLATION-CHOICE]), the bus the plug-ins run on (optional,
[CXC-PC-RULE-BUS-OPTIONAL]), the status sink, its own section's validator and
renderer ([CXC-PC-HOST-SECTIONS]) and ``extra_panels``. Contract 0.3 adds two
OPTIONAL members, each with a base-class default so a host written against 0.2
runs unchanged: ``policy`` ([CXC-PC-V03-HOST-POLICY-HOOK]) and ``data_dir``
([CXC-PC-V03-UNINSTALL-DATA-CHOICE]). Run/stop go through the
library's runtimes (in-process, or the subprocess runner) at the level the host
chose. The host's name is checked against the host-name rule at construction.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .consent import ConsentContent, HostPermission
from .errors import PluginContractRefusal, Refusal
from .manifest import ISOLATION_LEVELS, check_host_name
from .version import HOST_CONTRACT


@dataclass(frozen=True)
class ConsentRequest:
    """What the gate decides on. ``accepted`` and ``operator`` carry the
    operator's affirmative act (a UI click or a CLI ``--consent``); a gate that
    waits for a person (Gnomon) ignores them and asks."""

    kind: str                      # "install" | "upgrade"
    domain: str
    version: str
    manifest_sha256: str
    content: ConsentContent
    operator: "str | None"
    accepted: bool


@dataclass(frozen=True)
class ConsentDecision:
    decision: str                  # "granted" | "refused"
    decided_by: str


@dataclass(frozen=True)
class Panel:
    """An extra Plugin Manager panel: rendered under the SAME prefix and auth.
    ``render(environ, identity)`` returns an HTML fragment."""

    slug: str
    title: str
    render: Callable[[dict, str], str]


@dataclass(frozen=True)
class PolicyView:
    """What the host's ``policy`` hook sees ([CXC-PC-V03-HOST-POLICY-HOOK] (1)):
    read-only, with a DEEP COPY of the manifest so the hook cannot change it."""

    domain: str
    version: str
    capabilities: "tuple[str, ...]"
    manifest: dict


@dataclass(frozen=True)
class HostWarning:
    """One host-required warning, under the grammar of [CXC-PC-V03-WARNINGS]
    (a plain mapping with the same three keys is accepted too)."""

    id: str
    title: str
    text: str


@dataclass(frozen=True)
class HostPolicy:
    """What ``Host.policy`` returns: ``warnings`` (host warnings, shown after
    the plug-in's, each acknowledged on its own) and ``refuse`` (a one-line
    string that stops the install or upgrade, or None)."""

    warnings: "tuple[HostWarning | dict, ...]" = field(default=())
    refuse: "str | None" = None


def policy_view(manifest_data: dict) -> PolicyView:
    caps = tuple(manifest_data.get("capabilities", ()))
    return PolicyView(domain=manifest_data["domain"], version=manifest_data["version"],
                      capabilities=caps, manifest=copy.deepcopy(manifest_data))


#: [CXC-PC-V05-UI-EXPOSURE] the values of ``Host.ui_exposure``
UI_EXPOSURES = ("loopback", "beyond-loopback")


_UNSET: Any = object()


def check_ui_exposure(value: Any) -> str:
    """[CXC-PC-V05-UI-EXPOSURE] rule (7): exactly "loopback" or "beyond-loopback"
    (lowercase, a str); anything else is REFUSED naming the member and the value."""
    if type(value) is not str or value not in UI_EXPOSURES:
        raise PluginContractRefusal(f"ui_exposure {value!r} REFUSED: must be exactly one "
                                    f"of {list(UI_EXPOSURES)}")
    return value


class Host:
    """Base class of a host. Subclasses override the protocol members."""

    contract = HOST_CONTRACT
    #: the auth hook: environ -> operator identity, or None to deny. A host
    #: that leaves it None cannot construct the Plugin Manager UI.
    auth_hook: "Callable[[dict], str | None] | None" = None
    #: the isolation levels this host supports ([CXC-PC-RUN]
    #: inprocess-collision-details, r19): a set drawn from {inprocess,
    #: subprocess}. Without subprocess, an in-process collision is refused;
    #: without inprocess, every plug-in runs at subprocess.
    isolation_levels: "frozenset[str]" = frozenset(ISOLATION_LEVELS)
    #: (0.5) [CXC-PC-V05-UI-EXPOSURE]: where this host exposes plug-in UIs,
    #: "loopback" (default) or "beyond-loopback". A host that exposes plug-in UIs
    #: beyond loopback MUST set "beyond-loopback"; an upgrade that adds, changes or
    #: removes ``ui`` is then a consent trigger.
    ui_exposure: str = "loopback"
    #: (0.6) whether a notice of a plug-in can wake an idle agent of this host; the consent
    #: screen says so, unless this is False
    notices_wake: bool = True

    def __init__(self, name: str, *, state_root: "str | Path",
                 minimum_isolation: str = "inprocess",
                 isolation_levels: "Iterable[str] | None" = None,
                 ui_exposure: Any = _UNSET):
        self.name = check_host_name(name)
        # assigned ONLY when given, like isolation_levels, so that a subclass's class-level
        # `ui_exposure = "beyond-loopback"` is honoured; the effective value (class or
        # instance) is checked again when the library is constructed with the host
        if ui_exposure is not _UNSET:
            check_ui_exposure(ui_exposure)
            self.ui_exposure = ui_exposure
        if minimum_isolation not in ISOLATION_LEVELS:
            raise PluginContractRefusal(f"minimum_isolation {minimum_isolation!r} must "
                                        f"be one of {list(ISOLATION_LEVELS)}")
        if isolation_levels is not None:
            levels = frozenset(isolation_levels)
            if not levels or not levels <= set(ISOLATION_LEVELS):
                raise PluginContractRefusal(
                    f"isolation_levels {sorted(levels)!r} must be a non-empty subset of "
                    f"{list(ISOLATION_LEVELS)}")
            self.isolation_levels = levels
        self.minimum_isolation = minimum_isolation
        self.state_root = Path(state_root)
        self.install_root = self.state_root / "installed"
        self.install_root.mkdir(parents=True, exist_ok=True)

    # ---- the protocol ----------------------------------------------------- #
    def consent_gate(self, request: ConsentRequest) -> ConsentDecision:
        raise NotImplementedError("a Host must implement consent_gate")

    def validate_section(self, section: Any) -> "list[Refusal]":
        raise NotImplementedError("a Host must validate its own section")

    def render_section(self, section: Any) -> "Sequence[HostPermission]":
        raise NotImplementedError("a Host must render its own section")

    def isolation_level(self, floor: str) -> str:
        """The ACTUAL level: never below the floor ([CXC-CS-ISOLATION-FLOOR]),
        never a level this host does not support. A host without inprocess
        runs everything at subprocess; a plug-in whose floor is a level the host
        lacks is refused."""
        level = ISOLATION_LEVELS[max(ISOLATION_LEVELS.index(floor),
                                     ISOLATION_LEVELS.index(self.minimum_isolation))]
        if level == "inprocess" and "inprocess" not in self.isolation_levels:
            level = "subprocess"
        if level not in self.isolation_levels:
            raise PluginContractRefusal(
                f"host {self.name!r} supports only {sorted(self.isolation_levels)}; it "
                f"cannot run a plug-in at {level!r} (isolation floor {floor!r})")
        return level

    def bus(self):
        """The ComposeBus the host's plug-ins run on, or None (no bus attached)."""
        return None

    def publish_status(self, domain: str, status: str) -> None:
        """The status sink. Default: nothing beyond the manager's own record."""

    def extra_panels(self) -> "list[Panel]":
        return []

    def assign_ui_port(self, domain: str) -> int:
        """(0.5.1) [CXC-PC-V05-UI-PROCESS] rule (2): the port the HOST assigns to the
        runner of a plug-in that declares ``ui`` at the subprocess level: an integer
        from 1 to 65535 that nothing is listening on at the time. Called once at
        each launch, never at the in-process level. Default: a free loopback port
        found by binding port 0 and releasing it; a host that keeps its own port
        table overrides this. The library never opens, connects to or checks it."""
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def ui_home(self, domain: str) -> "dict | None":
        """(0.6) Where the page of a plug-in that declares ``ui.home_network`` can also be
        reached: None (the default), or ``{"host": "<IPv4 address>", "token": "<text>"}``
        with a token that is new at each call. Called once at each launch, never at the
        in-process level. The plug-in then listens at its port on that address too, and
        the host opens the page there with ``?ui_token=<token>``. When the address changes,
        the host starts the plug-in again."""
        return None

    # ---- (0.3) the two optional members ----------------------------------- #
    def policy(self, view: PolicyView) -> HostPolicy:
        """[CXC-PC-V03-HOST-POLICY-HOOK]: host-required warnings keyed on the
        declared capabilities, and an optional refusal by policy. MUST be free
        of side effects: the library calls it at prepare and again at install
        or upgrade. Default: no warnings and no refusal."""
        return HostPolicy()

    def data_dir(self, domain: str) -> Path:
        """[CXC-PC-V03-UNINSTALL-DATA-CHOICE] / [CXC-PC-V03-RULING-DATA-FOLDER]:
        the plug-in's data folder, ``<state_root>/data/<domain>`` by default. (0.6)
        The plug-in is told its full path as ``data_dir`` before each start. The
        library creates, reads and writes nothing in it; it only removes it, at
        uninstall with ``delete_data``, after a path-safety preflight."""
        return self.state_root / "data" / domain
