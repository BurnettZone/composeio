"""ComposeIOBus — the central bus implementation.

This is the reference implementation of the ComposeIO bus protocol.
All other implementations (firmware, Arduino library, etc.) must produce
identical behavior for the same config and event sequence.

DP-CIO-2: Pub/sub by namespace
DP-CIO-5: Local/global/remote scope with auto-resolution
DP-CIO-6: Transport-agnostic
DP-CIO-11: Graceful degradation
DP-CIO-17: Infrastructure namespaces (_bus/*)
"""

from __future__ import annotations
import copy
import math
import json
import threading
import time
import logging
from collections import OrderedDict
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping
from composebus.namespace import (
    Namespace, Scope, Authority, Cadence, check_positive_seconds)
from composebus.freshness import (
    UNKNOWN, FreshnessClass, Verdict, is_unknown,
)
from composebus.bus_clock import BusClock, shared_clock
from composebus.state_engine import StateEngine
from composebus.transport import (
    Transport, BusMessage, MessageType, pattern_matches, check_gateway_id,
    reset_delivery_marks, _check_transport_id, _OWN_ID_ADVICE,
    MESSAGE_TYPE_PRIORITY, PRIORITY_MASK,
    priority_for_namespace as _module_priority_for_namespace,
)
from composebus.transport_local import LocalTransport
from composebus.module import Module
from composebus import selector as sel

logger = logging.getLogger("composeio.bus")

#: Sentinel for "absent" where None is a legitimate stored value.
_MISSING = object()


# --------------------------------------------------------------------------- #
# THE PERIODIC INFRASTRUCTURE CADENCES
# --------------------------------------------------------------------------- #
# These are DEFAULTS FOR A DECLARATION, not constants the publisher reads. The
# clock reads the interval off the NAMESPACE; changing it in YAML or by
# re-registering changes the cadence, which is the whole of what [D4] ratified.
#
# 1 Hz for `_bus/time`, from David: "if `_bus/time` is a time signal ... it
# should be published @ 1 Hz."
BUS_TIME_INTERVAL_S = 1.0

# 5 s for the heartbeat, and the asymmetry with the clock is deliberate. The
# heartbeat answers "is this node alive", whose useful resolution is seconds,
# not one second; at D4's 3x convention that is a 15 s death declaration, which
# survives a Wi-Fi hiccup without making a genuinely dead node linger. Beating
# it at 1 Hz would quintuple the fleet's idle traffic to sharpen a verdict
# nobody consumes faster.
BUS_HEARTBEAT_INTERVAL_S = 5.0


# --- The default plug-ins a bus installs at construction ---------------------
#
# [CXC-CS-DEFAULT-PLUGINS] / [CXC-CS-DEFAULT-PLUGIN-HOOKS]: every ComposeIOBus
# installs these five through each plug-in module's `install_default(bus)`.
# The names are the plug-ins' own `ComposePlugin.name` values. Listed in
# INSTALL ORDER, which is behaviour: time registers its start hook before
# liveness, so a starting bus ticks `_bus/time` before it beats.
#
# `ComposeIOBus(default_plugins=...)` chooses a subset. The usual reason is a
# CLIENT bus sharing a broker with a bus master: it must not put a second
# publisher on `_bus/time` (a namespace it does not own), but it should still
# beat, which `start(announce_time=False)` cannot give it because that skips
# every start hook, liveness included.
DEFAULT_PLUGINS: tuple[str, ...] = (
    "state_manager", "discovery", "time", "liveness", "log")


# --- Namespace patterns (trailing-glob) --------------------------------------
#
# [SPEC:CXC-FLOW] [CXC-FL-PATTERN]: ONE pattern language serves discovery
# filtering AND runtime subscription.  Deliberately minimal — a TRAILING
# glob only, aligned with MQTT's native `#` wildcard so the same pattern
# maps 1:1 onto a transport-level subscription:
#
#     "jumpdrive/*"   -> "jumpdrive" and everything under "jumpdrive/"
#     "*"             -> every namespace
#
# Mid-pattern wildcards ("a/*/b") are NOT supported: they have no exact
# MQTT equivalent per-level semantics in our namespace model and would be
# inventing bus semantics — extend only via a spec change.

def is_pattern(name: str) -> bool:
    """True when *name* is a namespace pattern rather than an exact name."""
    return name == "*" or name.endswith("/*")


# `pattern_matches` lives in composebus.transport (a transport's actuation
# table uses the same grammar) and is imported above, so
# `from composebus.bus import pattern_matches` keeps working.


def validate_pattern(pattern: str) -> None:
    """Reject anything but the sanctioned trailing-glob forms."""
    if "*" in pattern and not is_pattern(pattern):
        raise ValueError(
            f"unsupported namespace pattern {pattern!r}: only a trailing "
            f"glob ('prefix/*') or '*' is defined — mid-pattern wildcards "
            f"are not bus semantics (see [CXC-FL-PATTERN])")


def require_exact_name(name: str, call: str) -> None:
    """Refuse a glob (``*``) or an MQTT wildcard (``#``, ``+``) handed to an EXACT subscribe call
    ([CXC-PS-NO-SILENT-SUBSCRIBE]).

    ``subscribe`` and ``subscribe_events`` used to accept ``"a/*"``, make a
    namespace literally called ``a/*`` and never deliver to it: a subscription
    that cannot deliver, accepted without a word. A family is asked for with
    ``subscribe_pattern`` (states only, on every receipt, [CXC-PS-DELIVERY]).
    """
    if "#" in name or "+" in name:
        raise ValueError(
            f"{call}({name!r}): '#' and '+' are MQTT topic wildcards, not part "
            f"of an exact namespace name, and this call would never deliver. "
            f"For a family use subscribe_pattern('prefix/*', cb) or "
            f"subscribe_pattern('*', cb) — see [CXC-PS-NO-SILENT-SUBSCRIBE]")
    if "*" in name:
        raise ValueError(
            f"{call}({name!r}): a '*' is not part of an exact namespace name, "
            f"and this call would never deliver. For a family use "
            f"subscribe_pattern({name!r}, cb) (trailing glob 'prefix/*' or '*'; "
            f"states only, called on every receipt) — see [CXC-PS-DELIVERY]")


_EMPTY_MAP: Mapping = MappingProxyType({})


@dataclass(frozen=True)
class Attachments:
    """An immutable snapshot of a bus's attachment registry
    ([REQ-BUS-ATTACHMENT-REGISTRY]). Built anew on every attach, detach and
    `mark_protected` and swapped in one step, so a reader (spec B's
    ActuationGuard) reads it on its delivering thread with no lock; a returned
    snapshot never changes.

    * `bridges`: each attached bridge id -> its `allows(name) -> bool` (the
      bus bridge comes in a later version);
    * `bridge_routes`: each attached bridge id -> the `routes` callable given to
      `attach_bridge`, or None ([REQ-BUS-ATTACHMENT-REGISTRY]);
    * `transports`: each attached transport_id -> its `allows(name,
      peer_id=None) -> bool`;
    * `protected`: the names ActuationGuards protect on the bus.
    """

    bridges: Mapping[str, Callable[[str], bool]] = field(default_factory=lambda: _EMPTY_MAP)
    transports: Mapping[str, Callable[..., bool]] = field(default_factory=lambda: _EMPTY_MAP)
    protected: frozenset = frozenset()
    bridge_routes: Mapping[str, "Callable[[], tuple] | None"] = field(default_factory=lambda: _EMPTY_MAP)


def _transport_id_of(transport) -> str:
    """A connector's transport_id. A duck-typed connector that is not a
    composebus Transport, and has no id, takes its class's `kind` or the base
    kind `transport`."""
    tid = getattr(transport, "transport_id", None)
    if tid is None:
        tid = getattr(type(transport), "kind", None) or Transport.kind
    return tid


def _allows_nothing(name: str, peer_id: str | None = None) -> bool:
    return False


def _declared_event_max_age(declared: dict) -> "float | None":
    """`register_namespace`'s keyword-only `event_max_age_s` from its
    `**declared`: None when absent, else checked by check_positive_seconds
    (ValueError). Any other keyword raises TypeError, as an undeclared
    parameter would."""
    unknown = sorted(set(declared) - {"event_max_age_s"})
    if unknown:
        raise TypeError(
            f"register_namespace() got an unexpected keyword argument "
            f"{unknown[0]!r}")
    event_max_age_s = declared.get("event_max_age_s")
    if event_max_age_s is not None:
        check_positive_seconds(event_max_age_s, "event_max_age_s")
    return event_max_age_s


#: How many (source, namespace) pairs `late_present_at` holds at most.
LATE_PRESENT_AT_CAPACITY = 1024
#: The kernel seq is one 32-bit counter per (bus, source, namespace).
SEQ_MODULUS = 1 << 32


class ComposeIOBus:
    """The ComposeIO bus — namespace registry, pub/sub, scope resolution.

    The bus manages namespaces, routes messages between transports,
    and provides the API that modules and applications use.
    """

    def __init__(
        self,
        bus_id: str = "bus-0",
        local_transport: LocalTransport | None = None,
        global_transport: Transport | None = None,
        remote_transport: Transport | None = None,
        clock: Callable[[], float] | None = None,
        default_plugins: "Iterable[str] | None" = None,
    ):
        """`default_plugins` names the default plug-ins to install (see
        `DEFAULT_PLUGINS`). None, the default, installs all five, exactly as
        before. A name not in `DEFAULT_PLUGINS` raises ValueError. A bus
        without a plug-in refuses that plug-in's delegating methods with a
        RuntimeError naming it (`add_binding` needs state_manager,
        `publish_log` needs log, `publish_heartbeat`/`beat_for` and the
        heartbeat receiver need liveness)."""
        self.bus_id = bus_id
        chosen = self._chosen_default_plugins(default_plugins)
        #: The default plug-ins this bus installed, in install order.
        self.default_plugins: tuple[str, ...] = tuple(
            n for n in DEFAULT_PLUGINS if n in chosen)
        # THE RECEIVER'S MONOTONIC CLOCK  [D4]. Named `_mono`, not `_clock`:
        # `self._clock` is already the BusClock (the periodic TICK SOURCE), and
        # these are opposite things — one DRIVES emissions, the other MEASURES
        # elapsed time for expiry. Reusing the name would have been a silent
        # overwrite of the tick source at construction.
        self._mono: Callable[[], float] = clock if clock is not None else time.monotonic
        # THE HEARTBEAT RECEIVER now lives in the default LIVENESS plugin
        # ([CXC-CS-EXTRACTION-INVENTORY] extraction 3); `_heartbeat_rx` is a
        # DELEGATING PROPERTY onto that engine's receiver so the kernel's
        # single-namespace freshness read-path (which legitimately stays kernel)
        # keeps consulting the same object unchanged.
        #: namespace -> the node id last seen publishing it, so a quiet-by-
        #: construction namespace can be routed to its node's heartbeat.
        self._ns_publisher: dict[str, str] = {}
        self._freshness_classes: dict[str, FreshnessClass] = {}
        self._namespaces: dict[str, Namespace] = {}
        self._modules: dict[str, Module] = {}
        self._init_kernel_state()

        # Transport CONNECTORS, MULTI-ATTACH per scope-class ([CXC-CBK-STANDUP]
        # multi-attach: the bus root holds a LIST of connectors per scope-class,
        # where it once held a single one). A kernel
        # is not limited to one connector per scope: a same-node MQTT<->CAN
        # bridge COLLAPSES into two connectors attached to one kernel. The
        # single-valued `_local`/`_global`/`_remote` names survive as PROPERTIES
        # over these lists (getter = first, setter = replace) so every existing
        # reader and the app.py attach/detach writer are byte-for-byte
        # unaffected. A connector is a membrane, never a mediator: it forwards by
        # scope and encodes for the wire, and NEVER transforms
        # ([CXC-CBK-CONNECTOR-NEVER-TRANSFORMS]).
        self._local_connectors: list = [local_transport or LocalTransport()]
        # The LocalTransport the bus makes for itself when none is given is
        # private to this bus: no one else can deliver through it, so it is not
        # an attachment and is not in the registry. One PASSED in is attached
        # exactly as attach_connector would attach it ([REQ-BUS-ATTACHMENT-
        # REGISTRY]); it is registered at the end of construction.
        self._private_local = None if local_transport is not None else self._local_connectors[0]
        self._global_connectors: list = (
            [] if global_transport is None else [global_transport])
        self._remote_connectors: list = (
            [] if remote_transport is None else [remote_transport])

        # THE LIVENESS-ORACLE HOOK (node-liveness is a PLUGIN; the kernel consults
        # it via a sanctioned oracle hook). When a liveness plugin sets this, the read-
        # path node-alive verdict defers to it; unset, the kernel falls back to
        # its own built-in heartbeat receiver, so behavior is unchanged until a
        # plugin claims the seam.
        self._liveness_oracle: Callable[[str], bool] | None = None

        # POST-PUBLISH HOOKS — the seam a reactive plugin (state_manager) binds
        # to so the kernel itself never transforms ([DX-CONNECTOR-FORWARDS-NEVER-
        # TRANSFORMS]). Fired at the exact call site the baked-in bindings engine
        # used, so ordering is preserved when the engine moves out of the kernel.
        self._post_publish_hooks: list[Callable[[str, Any], None]] = []

        # MODULE-REGISTRATION HOOKS — the seam the discovery plugin binds to so
        # the kernel no longer owns the `_bus/discovery` announce.
        self._module_hooks: list[Callable[[Module], None]] = []

        # LIFECYCLE HOOKS — the START/STOP seam the PERIODIC default plugins
        # (time, liveness) bind to ([CXC-CS-DEFAULT-PLUGIN-HOOKS]). Unlike the
        # event-driven post-publish/module hooks, the time/heartbeat sheds are
        # lifecycle-bound: a start-hook lets a plugin attach a periodic publisher
        # to the process clock, a stop-hook lets it detach with no orphan tick.
        # Fired at the EXACT sites the bus starts/stops its BusClock ticks.
        self._start_hooks: list[Callable[["ComposeIOBus"], None]] = []
        self._stop_hooks: list[Callable[["ComposeIOBus"], None]] = []

        # Selector state for dynamic namespaces (DP-CIO-21)
        self._selector_values: dict[str, Any] = {}

        # Message log for debugging/monitoring
        self._message_log: list[BusMessage] = []
        self._log_limit = 1000

        # Callbacks for bus-level events
        self._on_message_callbacks: list[Callable[[BusMessage], None]] = []

        # Pattern (trailing-glob) state subscribers ([CXC-FL-PATTERN]):
        # list of (pattern, callback).  Notified on every state publish
        # whose namespace matches — local publishes AND transport arrivals,
        # including namespaces first seen after the subscription.
        self._pattern_subs: list[tuple[str, Callable]] = []

        # SELF-ECHO SUPPRESSION ([SPEC:CXC-PATSUB] [CXC-PS-NO-SELF-ECHO]).
        # Fingerprints of the envelopes THIS bus handed to an external
        # transport, most-recent last, used as an ordered set (insertion order
        # is a dict guarantee since 3.7).  See `_remember_emitted`.
        self._emitted_fingerprints: dict[str, None] = {}
        # Guards _emitted_fingerprints. publish_* is called from many threads
        # at once (the console's ~20 source threads; SOB-C8) and the incoming
        # dispatch runs on the transport's thread. Unguarded, two publishers
        # evicting together both `del` the same oldest key (KeyError) or one
        # iterates while another inserts (RuntimeError), and either raises out
        # of publish_state BEFORE connector.send: the message is lost.
        self._emitted_lock = threading.Lock()

        # --- THE PERIODIC INFRASTRUCTURE NAMESPACES  [D4] ------------------
        # Registered HERE, at construction, rather than at the send site: a
        # namespace that is only ever an argument to `_send_message` has no
        # object to hang a declaration on, and D4's whole mechanism is a
        # DECLARATION. `_bus/time` was exactly that — a bare send — which is
        # part of why it stayed a single stale integer for the life of the
        # project. Registering it makes its cadence inspectable, re-declarable
        # and YAML-overridable like every other namespace.
        #
        # The engines are `json` deliberately: `_bus/time` carries a uint32 and
        # `_bus/heartbeat` a small dict, and a `binary` engine handed either one
        # raises inside a Tk callback and aborts the process.
        #
        # Both declare `hold=False`: each tick is worthless once the next one
        # is due, and a tick a transport held through a link drop and flushed
        # on reconnect would be aged from its ARRIVAL by every receiver
        # ([CXC-FRESH-MONOTONIC]) — a beat for a node removed during the drop
        # would make it read alive for three more intervals. The bus stamps the
        # declaration onto each message (`_send_message`); the transports drop
        # such a message while disconnected instead of queueing it.
        self.register_namespace(
            "_bus/time", "json", scope=Scope.GLOBAL,
            label="Bus Time", refresh_interval=BUS_TIME_INTERVAL_S,
            hold=False)
        self.register_namespace(
            "_bus/heartbeat", "json", scope=Scope.GLOBAL,
            label="Bus Heartbeat", refresh_interval=BUS_HEARTBEAT_INTERVAL_S,
            hold=False)

        self._clock: "BusClock | None" = None
        # NOTE: the `_bus/time` cadence bookkeeping (`clock_interval`) now lives
        # on the default TIME plugin's engine; the kernel keeps only `_clock` as
        # the "is a periodic clock active" marker set at the hook-fire sites.
        self._started_at: float = time.time()
        # NOTE: `_countdown_claims` used to be initialized HERE — a countdown
        # concern leaked into the kernel constructor. It now lives with
        # countdown (`CountdownService._claims_for`), created lazily on the bus
        # object, so the kernel no longer carries a subsystem's private table.

        self._install_default_plugins(chosen)

        # Register the connectors given to the constructor, now that the bus is
        # whole, so each one's on_attach sees a complete bus. A duplicate
        # transport_id among them raises ValueError here.
        self._commit_connectors({})

    @staticmethod
    def _chosen_default_plugins(default_plugins) -> frozenset:
        """The default plug-ins `__init__` installs: all of DEFAULT_PLUGINS for
        None; a bare string raises TypeError, an unknown name ValueError."""
        if default_plugins is None:
            return frozenset(DEFAULT_PLUGINS)
        if isinstance(default_plugins, str):
            # A bare string would iterate as characters and fail on 's'.
            raise TypeError(
                "default_plugins takes a collection of plug-in names, "
                f"not a single string ({default_plugins!r})")
        chosen = frozenset(default_plugins)
        unknown = sorted(chosen - frozenset(DEFAULT_PLUGINS))
        if unknown:
            raise ValueError(
                f"unknown default plug-in(s) {unknown}; the defaults are "
                f"{list(DEFAULT_PLUGINS)}")
        return chosen

    def _init_kernel_state(self) -> None:
        """The kernel's seq and publish counters, bus-time state, attachment
        registry and tables, set by `__init__` before any connector or
        plug-in."""
        # THE KERNEL SEQ, composebus 0.1.6 ([REQ-SEQ-FIELD-AT-BRIDGE]): one
        # 32-bit counter per (source, namespace) on this bus, so two publishers
        # on one namespace count independently and a receiver can check each
        # pair (SeqChecker). 0.1.5 kept one 16-bit counter per bus. Locked:
        # the counter is load-bearing now, so two threads must never be handed
        # the same number.
        self._seq_counters: dict[tuple[str, str], int] = {}
        self._seq_lock = threading.Lock()
        #: The last `_bus/time` tick this bus published (the time plugin sets
        #: it). `bus_time()` is the bus time itself.
        self._bus_time: float = time.time()
        #: The last value `bus_time()` returned: it never returns less
        #: ([REQ-PRESENT-AT-LATE]).
        self._bus_time_returned: "float | None" = None
        self._bus_time_lock = threading.Lock()
        # THE PUBLISH ORDINAL ([REQ-SEQ-FIELD-AT-BRIDGE]): one bus-wide monotonic
        # counter, a Python int that never wraps, set on every local publish.
        self._publish_ordinal = 0
        self._ordinal_lock = threading.Lock()
        # INCOMING WIRING ([REQ-BUS-ARRIVAL-STAMP]): True between start() and stop().
        # A connector attached while it is True is wired by the kernel at
        # attach. `_wired_incoming` holds every transport whose incoming
        # dispatch this bus has registered, so wiring is idempotent.
        self._started = False
        self._wired_incoming: list = []
        # THE ATTACHMENT REGISTRY ([REQ-BUS-ATTACHMENT-REGISTRY]): copy-on-
        # write; writers hold the lock, readers read `_attachments` with none.
        self._registry_lock = threading.RLock()
        self._attachments = Attachments()
        self._bridge_entries: dict[str, tuple] = {}
        # THE LOOPBACK TOKEN ([REQ-BUS-ARRIVAL-STAMP]): written on this bus's
        # own local publish, so its incoming dispatch on a local connector
        # recognises its own loopback by identity, never by content. Private.
        self._loopback_token = object()
        # LATE present_at ([REQ-PRESENT-AT-LATE]): (source, namespace) ->
        # (count, last lateness in s), at most LATE_PRESENT_AT_CAPACITY pairs.
        self._late_present_at: "OrderedDict[tuple[str, str], tuple[int, float]]" = OrderedDict()
        self._late_present_at_evicted = 0
        self._late_lock = threading.Lock()
        # THE BUS'S OWN TABLE OF PRIORITY TIERS ([REQ-BUS-PRIORITY-TIER-TABLE]),
        # empty at construction; the module table is never touched by it.
        self._priority_table: dict[str, int] = {}
        self._priority_lock = threading.Lock()
        # RECEIPT SUBSCRIBERS ([REQ-BUS-RECEIPT-SUBSCRIPTION]): exact name -> callbacks
        # handed the BusMessage of every STATE receipt, change or not.
        self._receipt_subs: dict[str, list] = {}
        # One subscribe or unsubscribe of a pattern, or one attach, at a time: a
        # connector attached later is told every pattern subscription, none missed.
        self._pattern_lock = threading.RLock()
        # (pattern, name) -> the value that pattern's subscribers last saw for the
        # name, kept while an arrived copy for ANOTHER subscription has changed the
        # name without reaching them (`_notify_pattern_subs`). Own lock, never held
        # across a callback.
        self._pattern_old: dict[tuple, Any] = {}
        self._pattern_old_lock = threading.Lock()

    def _install_default_plugins(self, chosen: frozenset) -> None:
        """Install the default plug-ins named in `chosen`, in DEFAULT_PLUGINS'
        order; called once by `__init__`, after the infrastructure namespaces."""
        # DEFAULT PLUGIN: the reactive BINDINGS ENGINE (state_manager) is
        # installed by default so a bare `ComposeIOBus()` keeps `add_binding`
        # working exactly as before — but the engine CODE lives in
        # `composeio.plugins.state_manager`, OUT of the kernel, because deriving
        # a target value from a source change is a TRANSFORM and the kernel must
        # never transform ([DX-CONNECTOR-FORWARDS-NEVER-TRANSFORMS]). It binds
        # via the post-publish hook, fired at the exact site the baked-in engine
        # used, so ordering is preserved.
        self._binding_engine = None
        if "state_manager" in chosen:
            from composebus.plugins.state_manager import install_default as _sm_install
            _sm_install(self)

        # DEFAULT PLUGIN: module DISCOVERY (`_bus/discovery`) is shed to the
        # discovery plugin, installed by default so a bare bus still announces
        # module registrations — but the announce CODE lives in the plugin.
        if "discovery" in chosen:
            from composebus.plugins.discovery import install_default as _disc_install
            _disc_install(self)

        # DEFAULT PLUGIN: the `_bus/time` 1 Hz publisher is shed to the TIME
        # plugin ([CXC-CS-EXTRACTION-INVENTORY] extraction 2). Installed by
        # default so a bare bus still ticks `_bus/time` identically — the engine
        # binds via the LIFECYCLE-HOOK seam, its immediate + periodic tick fired
        # at the exact site `start()` used. (Registered BEFORE liveness so the
        # start-hook order is time-then-heartbeat, matching the former `start()`.)
        self._time_engine = None
        if "time" in chosen:
            from composebus.plugins.time import install_default as _time_install
            _time_install(self)

        # DEFAULT PLUGIN: the `_bus/heartbeat` publisher + node-liveness RECEIVER
        # are shed to the LIVENESS plugin ([CXC-CS-EXTRACTION-INVENTORY]
        # extraction 3; [CXC-CS-LIVENESS-FRESHNESS-SPLIT]). Installed by default
        # so a bare bus still beats AND still has a receiver backing
        # `node_is_alive`; the oracle seam (`set_liveness_oracle`) is unchanged.
        self._liveness_engine = None
        if "liveness" in chosen:
            from composebus.plugins.liveness import install_default as _live_install
            _live_install(self)

        # DEFAULT PLUGIN: log-mode publishing (`publish_log`) is shed to the LOG
        # plugin ([CXC-CS-EXTRACTION-INVENTORY] extraction 5). `bus.publish_log`
        # STAYS a callable method delegating to this engine (behavior-preservation
        # over a purer 'publish to the log namespace directly' shape, per the
        # governing decision). Non-periodic: it has no lifecycle hook.
        self._log_engine = None
        if "log" in chosen:
            from composebus.plugins.log import install_default as _log_install
            _log_install(self)

    # --- Self-echo suppression ([SPEC:CXC-PATSUB] [CXC-PS-NO-SELF-ECHO]) ---
    #
    # THE FIX IS NOT HERE.  A transport that can promise it never hands a bus's
    # own sends back says so (`Transport.echoes_own_sends = False`; MQTT does,
    # with the v5 `noLocal` subscription option) and this memory is not kept at
    # all.  A memory of what was sent always has an edge, and a state delivered
    # late from it is an OLD value written over a new one, so the stable fix
    # removes the echo.
    #
    # THIS IS THE FALLBACK for a transport that still echoes.  A record is kept
    # until its echo arrives or SELF_ECHO_WINDOW_S has passed, whichever is
    # first.  Its two edges, both stated:
    #   * an echo later than the window is not recognised: it is dispatched as a
    #     peer message and, for a STATE, can regress the value (fails open);
    #   * SELF_ECHO_MEMORY is the hard cap, far above any burst the window can
    #     hold at the measured send rate; a record the cap evicts while it is
    #     still younger than the window is COUNTED (`self_echo_early_evictions`)
    #     and LOGGED, at most once per SELF_ECHO_LOG_INTERVAL_S, never silent.
    SELF_ECHO_WINDOW_S = 30.0
    SELF_ECHO_MEMORY = 16384
    SELF_ECHO_LOG_INTERVAL_S = 60.0
    _echo_clock = staticmethod(time.monotonic)
    # Per-instance counters, defaulted here (an int or None) and rebound on the
    # instance at first use, so `__init__` is not touched.  Guarded by
    # `_emitted_lock`.
    _early_evictions = 0
    _early_evictions_reported = 0
    _early_evictions_logged_at: "float | None" = None

    @property
    def self_echo_early_evictions(self) -> int:
        """How many remembered sends the cap has evicted while still younger
        than the window (each is an echo that may no longer be recognised)."""
        return self._early_evictions

    @staticmethod
    def _echo_fingerprint(message: BusMessage) -> str:
        """The identity of an envelope, for self-echo matching.

        The FULL serialized envelope — `ts` and `seq` included — because that
        is what makes this envelope-identity and NOT content dedup.  Two
        genuine publishes of the same value differ in both fields and so can
        never collide; a broker echo is byte-identical BY CONSTRUCTION,
        because it is literally the bytes we just sent, round-tripped through
        `to_json` / `from_json`.  Sorted keys so the two serializations are
        comparable regardless of field insertion order.
        """
        return json.dumps(message.to_json(), sort_keys=True,
                          separators=(",", ":"))

    def _external_may_echo(self) -> bool:
        """True unless EVERY external connector promises not to echo."""
        return any(getattr(c, "echoes_own_sends", True)
                   for c in self._global_connectors + self._remote_connectors)

    def _remember_emitted(self, message: BusMessage):
        """Record an envelope this bus is handing to an EXTERNAL transport."""
        if not self._external_may_echo():
            return
        fp = self._echo_fingerprint(message)
        with self._emitted_lock:
            report = self._store_emitted(fp)
        if report:
            logger.warning(
                "self-echo memory full: %d remembered send(s) younger than the "
                "%.0f s window were evicted (self_echo_early_evictions=%d in "
                "total). An echo of an evicted send is no longer recognised and "
                "is dispatched as a peer message; for a state it can regress the "
                "value to an older one. MQTT avoids this with noLocal; this "
                "transport does not.",
                report, self.SELF_ECHO_WINDOW_S, self._early_evictions)

    def _store_emitted(self, fp: str) -> int:
        """Remember `fp`, age out and cap the memory.  -> early evictions to
        report now (0: none, or already reported within the log interval).
        Called with `_emitted_lock` held."""
        fps = self._emitted_fingerprints
        now = self._echo_clock()
        fps[fp] = now
        horizon = now - self.SELF_ECHO_WINDOW_S
        early = 0
        while fps:
            oldest = next(iter(fps))
            if fps[oldest] >= horizon:
                if len(fps) <= self.SELF_ECHO_MEMORY:
                    break
                early += 1
            del fps[oldest]
        if not early:
            return 0
        self._early_evictions += early
        return self._eviction_report_due(now)

    def _eviction_report_due(self, now: float) -> int:
        """How many early evictions to log now, or 0 inside the log interval.
        Called with `_emitted_lock` held."""
        last = self._early_evictions_logged_at
        if last is not None and now - last < self.SELF_ECHO_LOG_INTERVAL_S:
            return 0
        self._early_evictions_logged_at = now
        due = self._early_evictions - self._early_evictions_reported
        self._early_evictions_reported = self._early_evictions
        return due

    def _is_own_echo(self, message: BusMessage) -> bool:
        """True if *message* is this bus's own emission coming back.

        CONSUMES the record on a match, so exactly ONE echo is suppressed per
        emission — a second copy (a genuinely duplicated publisher, which is a
        different defect with a different fix, [CXC-IC-SINGLETON]) still gets
        through and stays visible rather than being silently absorbed here.
        """
        fp = self._echo_fingerprint(message)
        with self._emitted_lock:
            return self._emitted_fingerprints.pop(fp, _MISSING) is not _MISSING

    # --- Connectors: MULTI-ATTACH per scope-class ------------------------- #
    #
    # The single-valued `_local`/`_global`/`_remote` are the FIRST connector of
    # their scope-class, exposed as read/write properties so the historical
    # contract (`bus._global`, `bus._global = t`, `bus._global = None`,
    # `hasattr(bus, "_global")`) is preserved exactly. `attach_connector` is the
    # NEW multi-attach entry point; internal routing iterates the lists.

    _CONNECTOR_LISTS = {
        "local": "_local_connectors",
        "global": "_global_connectors",
        "remote": "_remote_connectors",
    }

    @property
    def _local(self):
        return self._local_connectors[0] if self._local_connectors else None

    @_local.setter
    def _local(self, transport):
        self._commit_connectors(
            {"_local_connectors": [] if transport is None else [transport]})

    @property
    def _global(self):
        return self._global_connectors[0] if self._global_connectors else None

    @_global.setter
    def _global(self, transport):
        self._commit_connectors(
            {"_global_connectors": [] if transport is None else [transport]})

    @property
    def _remote(self):
        return self._remote_connectors[0] if self._remote_connectors else None

    @_remote.setter
    def _remote(self, transport):
        self._commit_connectors(
            {"_remote_connectors": [] if transport is None else [transport]})

    def attach_connector(self, transport, scope_class: str = "global") -> None:
        """Attach a connector to a scope-class, MULTI-ATTACH ([CXC-CBK-STANDUP]).

        More than one connector may be live at once on the same kernel — this is
        the native form of what a same-node bridge did by hand. If the bus is
        already started the caller is responsible for starting the connector
        (standup attaches BEFORE start; a late attach is an operator choice).
        """
        key = self._CONNECTOR_LISTS.get(scope_class)
        if key is None:
            raise ValueError(
                f"unknown scope-class {scope_class!r}; expected one of "
                f"{sorted(self._CONNECTOR_LISTS)}")
        # composebus 0.1.6: the transport is registered under its transport_id
        # ([REQ-TRANSPORT-ID]); a duplicate id, or one containing ':', raises
        # ValueError and leaves the bus unchanged.
        self._commit_connectors({key: [*getattr(self, key), transport]})

    # --- The attachment registry ([REQ-BUS-ATTACHMENT-REGISTRY]) ----------- #

    def _commit_connectors(self, changes: dict) -> None:
        """Replace the connector lists named in `changes` and rebuild the
        transport registry from all of them, in one step. Validates first: a
        transport_id that contains ':' or is held by another transport raises
        ValueError and nothing changes. Then calls `on_attach(bus)` on each
        transport newly registered, after the snapshot that holds it is in
        place; an exception it raises is logged and does not undo the attach.

        An external connector new to the bus is told every subscription the bus
        already holds, as one made after it was attached would tell it
        (`_tell_new_connectors`): each pattern (`subscribe_pattern`) and each
        exact name that has a subscriber (`subscribe`). A transport that routes
        each copy to the subscriptions it was sent for (`BusMessage.delivered_for`,
        MQTT 5) sends a pattern or a name it was never asked for no copy of its
        own, so without this a pattern subscribed before the attach would hear
        nothing over it, and an exact subscriber only a pattern's copy. Done
        under the lock every pattern subscribe takes, so no pattern is missed."""
        with self._pattern_lock:
            self._commit_connectors_locked(changes)

    def _commit_connectors_locked(self, changes: dict) -> None:
        with self._registry_lock:
            lists = {k: list(getattr(self, k, []))
                     for k in self._CONNECTOR_LISTS.values()}
            lists.update({k: list(v) for k, v in changes.items()})
            entries = self._validated_entries(lists)
            before = {id(t) for t in self._registered_transports()}
            external_before = {id(t) for t in self._external_connectors}
            for key, value in lists.items():
                self.__dict__[key] = value
            self._transport_entries = entries
            self._publish_attachments()
        self._tell_new_connectors(external_before)
        # A CONNECTOR ATTACHED TO A STARTED BUS is wired by the kernel itself,
        # arrival stamp included ([REQ-BUS-ARRIVAL-STAMP]): a late connector with no
        # stamp would let its messages reach the guard looking native. Done
        # before on_attach. Idempotent, so a caller's own wiring is harmless.
        if getattr(self, "_started", False):
            for key in ("_local_connectors", "_global_connectors",
                        "_remote_connectors"):
                for t in lists[key]:
                    self._wire_transport_incoming(t)
        self._call_on_attach(entries, before)

    def _tell_new_connectors(self, external_before: set) -> None:
        """Tell each external connector whose id() is not in `external_before`
        every subscription the bus holds, as a subscription made after the
        attach tells it: `subscribe_pattern(pattern)` for each pattern
        subscription (where the transport has it), and `subscribe(name, ...)`
        for each exact name in `_exact_names_subscribed`. A local connector is
        told neither, as before for patterns: the rule is for a transport that
        hears only what it was asked for.

        An exact subscribe that runs alongside an attach is not missed: it
        adds its subscriber before it reads the connector lists, and the attach
        sets the lists before it reads the subscribers, so one of the two tells
        the new connector, or both (the MQTT transport subscribes a filter once
        per connection, so a second call adds no SUBSCRIBE)."""
        new = [t for t in self._external_connectors if id(t) not in external_before]
        if not new:
            return
        patterns = [p for p, _cb in list(getattr(self, "_pattern_subs", ()))]
        names = self._exact_names_subscribed()
        for t in new:
            sub = getattr(t, "subscribe_pattern", None)
            for pattern in patterns if sub is not None else ():
                sub(pattern)
            for name in names:
                t.subscribe(name, lambda msg: None)

    def _exact_names_subscribed(self) -> list:
        """Each exact name with a subscriber on this bus, once: a change or event
        subscriber on its namespace (`subscribe`, `subscribe_events`) or a
        receipt subscriber (`subscribe_receipts`). A name whose last subscriber
        has left, or that never had one, is not in it."""
        names = [name for name, ns in list(getattr(self, "_namespaces", {}).items())
                 if ns.has_local_subscribers()]
        names += [name for name, cbs in list(getattr(self, "_receipt_subs", {}).items())
                  if cbs]
        return list(dict.fromkeys(names))

    def _validated_entries(self, lists: dict) -> "dict[str, Any]":
        """transport_id -> transport over the connector lists in `lists`, the
        bus's private local connector left out. A transport_id that contains
        ':' or is held by another transport raises ValueError."""
        entries: dict[str, Any] = {}
        for key in ("_local_connectors", "_global_connectors",
                    "_remote_connectors"):
            for t in lists[key]:
                if t is self._private_local:
                    continue
                tid = _transport_id_of(t)
                _check_transport_id(tid)
                held = entries.get(tid)
                if held is not None and held is not t:
                    raise ValueError(
                        f"transport_id {tid!r} is already attached to bus "
                        f"{self.bus_id!r}; to give the second transport its "
                        f"own id, {_OWN_ID_ADVICE}")
                entries[tid] = t
        return entries

    def _call_on_attach(self, entries: dict, before: set) -> None:
        """`on_attach(bus)` on each transport of `entries` whose id() is not
        in `before`; an exception it raises is logged and does not undo the
        attach."""
        for t in entries.values():
            if id(t) in before:
                continue
            hook = getattr(t, "on_attach", None)
            if hook is None:
                continue
            try:
                hook(self)
            except Exception:
                logger.exception(
                    "on_attach of transport %r raised; the transport stays "
                    "attached", _transport_id_of(t))

    def _registered_transports(self) -> list:
        return list(getattr(self, "_transport_entries", {}).values())

    def _publish_attachments(self) -> None:
        """Build a new immutable snapshot and swap it in. Lock held."""
        entries = getattr(self, "_transport_entries", {})
        self._attachments = Attachments(
            bridges=MappingProxyType(
                {bid: e[0] for bid, e in self._bridge_entries.items()}),
            transports=MappingProxyType(
                {tid: (getattr(t, "allows", None) or _allows_nothing)
                 for tid, t in entries.items()}),
            protected=self._attachments.protected,
            bridge_routes=MappingProxyType(
                {bid: e[1] for bid, e in self._bridge_entries.items()}),
        )

    def attachments(self) -> Attachments:
        """The current registry snapshot. Never changes after it is returned."""
        return self._attachments

    def attach_bridge(self, bridge_id: str, allows: Callable[[str], bool],
                      routes: "Callable[[], tuple] | None" = None) -> None:
        """Register a bridge on this bus: `allows(name)` is True when a route of
        that bridge delivers `name` onto this bus; `routes()` gives the route
        forms that do, or None. The bus bridge that calls this comes in a later
        version; this one has only the registry, which the actuation guard reads.

        `bridge_id` is what the bridge writes into a message's `gw`, so it
        follows that field's rule: 1 to 8 characters from [a-z0-9-]. Any other
        id, or one already attached, raises ValueError and the registry is
        unchanged."""
        check_gateway_id(bridge_id)
        with self._registry_lock:
            if bridge_id in self._bridge_entries:
                raise ValueError(
                    f"bridge_id {bridge_id!r} is already attached to bus "
                    f"{self.bus_id!r}")
            self._bridge_entries = {**self._bridge_entries,
                                    bridge_id: (allows, routes)}
            self._publish_attachments()

    def detach_bridge(self, bridge_id: str) -> None:
        """Remove what `attach_bridge` registered (no-op if it is not attached)."""
        with self._registry_lock:
            if bridge_id not in self._bridge_entries:
                return
            entries = dict(self._bridge_entries)
            del entries[bridge_id]
            self._bridge_entries = entries
            self._publish_attachments()

    def mark_protected(self, name: str) -> None:
        """Record that an ActuationGuard protects `name` on this bus; the
        snapshot's `protected` is the set. Copy-on-write like an attach."""
        with self._registry_lock:
            current = self._attachments
            if name in current.protected:
                return
            self._attachments = Attachments(
                bridges=current.bridges, transports=current.transports,
                protected=current.protected | {name},
                bridge_routes=current.bridge_routes)

    def connectors(self, scope_class: str) -> list:
        """The live connectors for a scope-class (a copy)."""
        key = self._CONNECTOR_LISTS.get(scope_class)
        if key is None:
            raise ValueError(f"unknown scope-class {scope_class!r}")
        return list(getattr(self, key))

    @property
    def _external_connectors(self) -> list:
        """Every external (non-local) connector — global then remote."""
        return [*self._global_connectors, *self._remote_connectors]

    # --- The liveness-oracle hook ------------------------------------------- #

    def set_liveness_oracle(self, oracle: Callable[[str], bool] | None) -> None:
        """Install (or clear) the sanctioned node-liveness oracle.

        Node-liveness is a PLUGIN (publisher + receiver); the kernel's read-path
        verdict consults the oracle rather than owning the receiver. Clearing it
        restores the kernel's built-in fallback, so an unset oracle is a working
        default, not a dead read path.
        """
        self._liveness_oracle = oracle

    def register_post_publish_hook(
        self, hook: Callable[[str, Any], None]) -> None:
        """Register a `hook(namespace, new_value)` fired after every state
        publish, at the site the kernel's own bindings engine runs. This is how
        a reactive plugin observes source changes WITHOUT the kernel importing
        it, keeping transformation off the kernel ([DX-CONNECTOR-FORWARDS-NEVER-
        TRANSFORMS])."""
        self._post_publish_hooks.append(hook)

    def unregister_post_publish_hook(
        self, hook: Callable[[str, Any], None]) -> None:
        try:
            self._post_publish_hooks.remove(hook)
        except ValueError:
            pass

    # --- Lifecycle hooks: the START/STOP seam periodic plugins bind to ----- #
    # SYMMETRIC to the post-publish/module hooks, but for LIFECYCLE rather than
    # events: the time/heartbeat sheds are periodic publishers, so they attach at
    # bus start and detach at bus stop ([CXC-CS-DEFAULT-PLUGIN-HOOKS]).

    def register_start_hook(
        self, hook: Callable[["ComposeIOBus"], None]) -> None:
        """Register a `hook(bus)` fired when the bus STARTS its BusClock ticks.

        A periodic plugin (time, liveness) uses it to attach a periodic publisher
        to the process clock at the EXACT site the kernel's baked-in ticks
        started. Errors in a hook are logged, not fatal."""
        self._start_hooks.append(hook)

    def unregister_start_hook(
        self, hook: Callable[["ComposeIOBus"], None]) -> None:
        try:
            self._start_hooks.remove(hook)
        except ValueError:
            pass

    def register_stop_hook(
        self, hook: Callable[["ComposeIOBus"], None]) -> None:
        """Register a `hook(bus)` fired when the bus STOPS its BusClock ticks, so
        a plugin detaches its periodic publisher with NO orphan clock callback
        surviving into a stopped bus. Errors in a hook are logged, not fatal."""
        self._stop_hooks.append(hook)

    def unregister_stop_hook(
        self, hook: Callable[["ComposeIOBus"], None]) -> None:
        try:
            self._stop_hooks.remove(hook)
        except ValueError:
            pass

    # --- Lifecycle ---

    def _wire_transport_incoming(self, transport):
        """Register a wildcard subscriber on a transport so incoming messages
        are dispatched to the bus's namespace objects (state + event subscribers).

        Without this, messages received by a transport (e.g. MQTT) would only
        reach transport-level subscribers, not bus-level namespace subscribers.
        """
        # A LOCAL connector (composebus 0.1.6, [REQ-BUS-ARRIVAL-STAMP]) is an
        # entry like any other: what another bus or a plug-in host hands to a
        # local connector this bus shares is stamped and dispatched. Only this
        # bus's own publish, coming back through its own local loop, is not; it
        # is recognised by the loopback token, never by content, and the
        # fingerprint memory below is not used for it.
        # IDEMPOTENT ([REQ-BUS-ARRIVAL-STAMP]): a transport is wired at most once
        # per bus, whoever asks (start(), a late attach, or app.py).
        wired = self.__dict__.setdefault("_wired_incoming", [])
        if any(t is transport for t in wired):
            return
        wired.append(transport)
        is_local = any(c is transport for c in self._local_connectors)

        def _dispatch_incoming(msg: BusMessage):
            self._dispatch_incoming_message(msg, transport, is_local)

        transport.subscribe_all(_dispatch_incoming)

    def _is_own_return(self, msg: BusMessage, is_local: bool) -> bool:
        """True for this bus's own message coming back to it: on a local
        connector, its own publish carrying its loopback token; on any other,
        its own echo."""
        if is_local:
            return getattr(msg, "loopback_token", None) is self._loopback_token
        # [CXC-PS-NO-SELF-ECHO]: our OWN publish, handed back by a
        # broadcast transport.  MQTT 3.1.1 has no `noLocal`, so a broker
        # delivers to every matching subscription INCLUDING the publisher's
        # own — and `subscribe_pattern` makes a bus that publishes a
        # namespace it also watches a subscriber to itself.  We already
        # dispatched this message locally at publish time; dispatching it
        # again is the second delivery the operator saw in the console.
        return self._is_own_echo(msg)

    def _dispatch_incoming_message(self, msg: BusMessage, transport,
                                   is_local: bool) -> None:
        """One message a wired transport delivered: dropped when it is this
        bus's own (`_is_own_return`), else stamped and dispatched to the
        namespace objects and the message callbacks.

        ONE COPY PER SUBSCRIPTION. A transport that receives a copy per matching
        subscription (MQTT 5) says which subscriptions a copy is for
        (`BusMessage.delivered_for`) and marks the one copy of a publish that
        is also the bus's (`BusMessage.for_bus`): the freshness receiver,
        events and the on_message monitors take that copy only. The
        namespace's value is set from every copy. Its change subscribers are
        called on a change only, so on a name that keeps its value a second
        copy of one value calls nobody; on a name that keeps no value
        (`declare_command(..., keeps_value=False)`), where the reset makes
        every copy look new, only the copy for the exact name calls them
        (`_apply_incoming_state`), so a pattern that overlaps the name does
        not make one send call them twice. A copy with no mark
        (`delivered_for` None: a transport that hands over one copy per
        message, or a broker that offers no subscription identifiers) is for
        every subscription, as before."""
        if self._is_own_return(msg, is_local):
            return
        # THE ARRIVAL STAMP, on a COPY: the delivering side may hand one
        # object to several buses ([REQ-BUS-ARRIVAL-STAMP]).
        msg = self._stamp_arrival(msg, transport)
        for_bus = getattr(msg, "for_bus", True)
        if for_bus:
            self._note_present_at(msg)
            # THE FRESHNESS RECEIVER SEES EVERY INBOUND MESSAGE, and it sees it
            # FIRST — before any engine validation can reject the payload and
            # `return` out of this function. A peer whose value violates our
            # engine is still a peer that is ALIVE, and losing its heartbeat
            # attribution because its data was malformed would condemn it for
            # the wrong reason. ⛔ HEARTBEAT messages reach neither branch below
            # (they are neither STATE nor EVENT), so before this line a beat
            # arrived at the bus and was counted by nothing at all.
            self._dispatch_freshness(msg)
        ns = self._namespaces.get(msg.namespace)
        if ns is None:
            # An UNKNOWN external namespace has an unknown value shape:
            # auto-create with the permissive json engine, not the
            # binary default — otherwise any non-binary outside signal
            # (e.g. tri_level 'charging') raised and was silently
            # dropped, making discovery deaf ([CXC-FL-DISCOVERY] fix).
            ns = self.ensure_namespace(msg.namespace,
                                       engine_config="json")
        # A COMMAND IS NEVER ACTED ON FROM A RETAINED COPY, whichever
        # transport handed it over: this function is the ONE place every
        # external delivery passes before a subscriber ([CXC-CBK-COMMAND-
        # NAMESPACE]). A dropped one falls through to the monitors below.
        if msg.type == MessageType.STATE and not self._drops_retained_command(ns, msg):
            if not self._apply_incoming_state(ns, msg):
                return
        elif msg.type == MessageType.EVENT and for_bus:
            ns.publish_event(msg.event_type, data=msg.data, source=msg.source)
        if for_bus:
            self._notify_message_callbacks(msg)

    def _apply_incoming_state(self, ns: Namespace, msg: BusMessage) -> bool:
        """Set the namespace from an arrived STATE copy and call the pattern and
        receipt subscribers the copy is for. -> False when the namespace's
        engine refused the value (logged; nothing else is called).

        On a name that keeps no value the reset makes every copy look new, so
        a copy that is for patterns only (`delivered_for` without the name)
        calls no exact subscriber: they are called from the copy for the exact
        name only. Its pattern subscribers are still given the value."""
        old = ns.value
        only = getattr(msg, "delivered_for", None)
        try:
            if ns.keeps_value or only is None or msg.namespace in only:
                new = ns.publish_state(msg.value, source=msg.source)
            else:
                new = ns._set_calling_no_subscriber(msg.value)
        except ValueError as e:
            # a REGISTERED engine rejecting an external value is a
            # peer contract violation — log, don't crash dispatch
            logger.warning(
                f"External value rejected on '{msg.namespace}': {e}")
            return False
        # The value publish_state returned, as the local and forward paths
        # pass: a name that keeps no value has already been reset, so
        # re-reading `ns.value` here would hand the pattern subscribers None.
        self._notify_pattern_subs(msg.namespace, new, old, only=only)
        if only is None or msg.namespace in only:
            self._notify_receipt_subs(msg)
        return True

    def _notify_message_callbacks(self, msg: BusMessage) -> None:
        """Bus monitors ([CXC-FL-DISCOVERY] fix): externally-received traffic
        is bus traffic — without this, on_message() monitors were deaf to the
        outside world (they only saw local sends). A COPY of the list, taken as
        the walk starts ([REQ-BUS-MESSAGE-CALLBACK-WALK])."""
        for cb in list(self._on_message_callbacks):
            try:
                cb(msg)
            except Exception as e:
                logger.error(f"Message callback error: {e}")

    def _stamp_arrival(self, msg: BusMessage, transport) -> BusMessage:
        """A copy of `msg` with arrived_via set from the connector's
        transport_id ([REQ-BUS-ARRIVAL-STAMP]): `<transport_id>`, or
        `<transport_id>:<detail>` when the transport wrote a stamp holding ':'
        (the detail is what follows its first ':'; whatever preceded it is
        overwritten). A via_gateway the transport set is kept; loopback_token
        is cleared. The object the delivering side holds is never written."""
        stamped = copy.copy(msg)
        tid = _transport_id_of(transport)
        prior = getattr(msg, "arrived_via", "") or ""
        if ":" in prior:
            stamped.arrived_via = f"{tid}:{prior.split(':', 1)[1]}"
        else:
            stamped.arrived_via = tid
        stamped.loopback_token = None
        # Another bus's publish order means nothing here ([REQ-SEQ-FIELD-AT-BRIDGE]).
        stamped.publish_ordinal = None
        return stamped

    def start(self, *, announce_time: bool = True):
        """Start the bus and all transports.

        Wires incoming message dispatch on external transports so that
        messages received from MQTT/UART/etc. are dispatched to the bus's
        namespace subscribers (state + event).

        ``announce_time=False`` suppresses the ``_bus/time`` tick this bus emits
        on start ([SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-WIRE-DELTAS]).  Default
        True, so every existing caller is byte-for-byte unaffected.

        WHY THE OPT-OUT EXISTS.  ``_bus/time`` is a bus MASTER's announcement —
        "here is my clock" — and the rest of the stack already treats it as
        per-bus infrastructure rather than shared traffic: ``peer/frame.py`` and
        ``peer/canbridge.py`` both DROP it explicitly with that reasoning.  A
        LEAF bus (a data source's self-created handle, sharing a broker with the
        app that actually owns the scene) announcing its own clock puts a second
        publisher on a namespace it does not own, and shows up in a capture-diff
        as a wire change nobody asked for.  Two masters on one broker is a clock
        argument, not a feature.
        """
        # composebus 0.1.6: the incoming dispatch is registered on LOCAL
        # connectors too ([REQ-BUS-ARRIVAL-STAMP]), at the
        # same moment as on the external ones. From here on, a connector
        # attached later is wired at its attach.
        self._started = True
        for connector in self._local_connectors:
            self._wire_transport_incoming(connector)
            connector.start()
        for connector in self._external_connectors:
            self._wire_transport_incoming(connector)
            connector.start()
        self._tell_transports_not_to_retain(
            [n for n, ns in self._namespaces.items() if ns.command])
        # Publish bus time on start.
        #
        # THE IMMEDIATE TICK SURVIVES THE UPGRADE TO A PERIODIC SIGNAL, and it
        # is not redundant with the clock: without it a subscriber present at
        # start would wait a whole interval for the first value, and the very
        # first thing a scene does is come up. Periodic AND prompt.
        # [D4]'s SEAM, FINALLY CONNECTED. Hand every transport the set of
        # namespaces that DECLARED a cadence, so MQTT can set a retained
        # message's expiry to the staleness timeout rather than the 24 h
        # horizon. Done for every bus, master or leaf: a leaf's retained values
        # deserve dating just as much, and the transport no-ops if it cannot use
        # the information.
        self._publish_refresh_intervals()

        if announce_time:
            # START the BusClock ticks. The kernel no longer owns the tick
            # handlers: it acquires the process clock and FIRES START HOOKS, and
            # the default time/liveness plugins attach their periodic publishers
            # (and emit the prompt `_bus/time` + `_bus/heartbeat` ticks) at this
            # exact site ([CXC-CS-DEFAULT-PLUGIN-HOOKS]). `announce_time=False`
            # skips it, so a LEAF bus stays silent exactly as before.
            self._start_clock()
        logger.info(f"Bus '{self.bus_id}' started")

    # --- THE 1 Hz SIGNAL ---------------------------------------------------- #

    def _publish_refresh_intervals(self) -> None:
        intervals = self.declared_refresh_intervals()
        if not intervals:
            return
        for transport in (*self._local_connectors, *self._external_connectors):
            try:
                transport.declare_refresh_intervals(intervals)
            except AttributeError:
                # A third-party or test-double transport predating this method.
                # Ignored rather than raised: the freshness contract is enforced
                # RECEIVER-side by design, so a transport that cannot carry a
                # cadence hint degrades to the 24 h horizon — the behaviour that
                # shipped with retain — rather than failing the bus start.
                logger.debug("transport %r has no declare_refresh_intervals",
                             type(transport).__name__)

    def _start_clock(self) -> None:
        """Acquire the process clock and FIRE START HOOKS.

        The kernel owns the SEAM and the lifecycle, never the tick handlers: the
        default TIME and LIVENESS plugins attach their periodic publishers here
        via `register_start_hook`, each reading its cadence off its own
        namespace ([CXC-CS-DEFAULT-PLUGIN-HOOKS]). `_clock` is set unconditionally
        so `is_clock_running` reports a started periodic clock — exactly as the
        baked-in version did — even if an operator re-declared a namespace
        event-driven and its plugin therefore attached no tick.

        A hook that raises is LOGGED AND SURVIVED: one misbehaving periodic
        publisher must not take the rest of bus start down with it.
        """
        self._clock = shared_clock()
        for hook in self._start_hooks:
            try:
                hook(self)
            except Exception as exc:
                logger.error(f"Bus start hook error: {exc}")

    def _stop_clock(self) -> None:
        """FIRE STOP HOOKS so periodic plugins detach their publishers, then
        drop the clock marker. Idempotent: a stop-hook whose plugin never
        attached (e.g. `announce_time=False`) detaches nothing."""
        for hook in self._stop_hooks:
            try:
                hook(self)
            except Exception as exc:
                logger.error(f"Bus stop hook error: {exc}")
        self._clock = None

    @property
    def clock_interval(self) -> float | None:
        """The cadence this bus's `_bus/time` tick is actually running at, or
        None. Owned by the default TIME plugin's engine ([CXC-CS-DEFAULT-PLUGINS])
        and surfaced here so the historical bus property keeps answering."""
        eng = getattr(self, "_time_engine", None)
        return eng.clock_interval if eng is not None else None

    @property
    def is_clock_running(self) -> bool:
        return self._clock is not None

    def declared_refresh_intervals(self) -> dict[str, float]:
        """Every namespace that DECLARED a periodic cadence — [D4]'s seam.

        This fills `MQTTTransport(refresh_intervals=...)`, which was built for
        the contract and then sat permanently empty because nothing could
        declare one. With it filled, a retained message's Message Expiry
        Interval becomes D4's staleness timeout instead of the 24 h horizon, so
        the broker drops a retained copy at the same instant the freshness
        contract would call it stale.

        EVENT_DRIVEN namespaces are deliberately ABSENT rather than present with
        a None. An expiry derived from `throttle/left` would delete its retained
        value during exactly the silence it was designed to have — reproducing
        the wiggle-the-levers symptom retain was added to fix.
        """
        return {name: ns.refresh_interval
                for name, ns in self._namespaces.items()
                if ns.cadence is Cadence.PERIODIC}

    def stop(self):
        """Stop the bus and all transports."""
        self._started = False
        self._stop_clock()
        for connector in (*self._local_connectors, *self._external_connectors):
            connector.stop()
        logger.info(f"Bus '{self.bus_id}' stopped")

    # --- Namespace Management ---

    def register_namespace(
        self,
        name: str,
        engine_config: str | dict = "binary",
        scope: Scope = Scope.AUTO,
        authority: Authority = Authority.LOCAL,
        label: str | None = None,
        mode: str = "state",
        retention: int = 100,
        access_publish: list[str] | None = None,
        access_subscribe: list[str] | None = None,
        refresh_interval: float | None = None,
        timeout: float | None = None,
        quiet_by_construction: bool = False,
        hold: bool | None = None,
        **declared,
    ) -> Namespace:
        """Register a namespace on the bus. Creates state engine from config.

        `refresh_interval` / `timeout` / `quiet_by_construction` are [D4]'s
        declared freshness contract; see `Namespace.staleness_timeout`.
        `hold=False` declares the namespace's messages worthless once stale, so
        a transport drops them while disconnected instead of holding them; see
        `Namespace.hold`. None = not declared here (True for a new namespace;
        unchanged on a re-registration).

        `event_max_age_s` (composebus 0.1.6, [REQ-BRIDGE-NAMESPACE-EVENT-MAX-
        AGE]) is the age limit of the namespace's events while they wait for a
        peer that is away (and, in a later version, in a bus bridge's queue):
        a positive number of seconds, default 60; zero, a
        negative number or a non-number raises ValueError. None = not declared
        here (60 for a new namespace; unchanged on a re-registration). It is
        keyword-only, taken from `**declared`; any other keyword there raises
        TypeError.
        """
        event_max_age_s = _declared_event_max_age(declared)
        if name in self._namespaces:
            ns = self._namespaces[name]
            if label and not ns.label:
                ns.label = label  # Update label if not already set
            if event_max_age_s is not None:
                ns.event_max_age_s = event_max_age_s
            if hold is not None and bool(hold) != ns.hold:
                if not hold and ns.quiet_by_construction:
                    raise ValueError(
                        f"namespace {name!r} is quiet_by_construction; "
                        f"hold=False is for periodic namespaces")
                ns.hold = bool(hold)
            # A RE-DECLARATION of the freshness contract is honoured, because
            # this is the one path an app has to declare a cadence on an
            # infrastructure namespace the bus registered for itself — which is
            # exactly how `_bus/time` gets re-tuned. Silently ignoring it would
            # make the declaration decorative on its own proving case.
            if (refresh_interval is not None or timeout is not None
                    or quiet_by_construction):
                # IN PLACE, never a fresh object: the existing Namespace holds
                # the subscriber lists, and replacing it here would silently
                # unsubscribe everything already listening — a re-declaration
                # is a change to the CONTRACT, not to the channel.
                ns.declare_freshness(
                    refresh_interval=refresh_interval, timeout=timeout,
                    quiet_by_construction=quiet_by_construction)
            return ns
        engine = StateEngine.from_config(engine_config)
        ns = Namespace(
            name, engine, scope=scope, authority=authority, label=label,
            mode=mode, retention=retention,
            access_publish=access_publish, access_subscribe=access_subscribe,
            refresh_interval=refresh_interval, timeout=timeout,
            quiet_by_construction=quiet_by_construction,
            hold=True if hold is None else bool(hold),
            # THE BUS'S monotonic clock, not the namespace's own default: every
            # age on this bus must be measured against ONE clock, or two
            # namespaces in the same freshness class could disagree about how
            # much time passed between them.
            clock=self._mono,
        )
        if event_max_age_s is not None:
            ns.event_max_age_s = event_max_age_s
        # A quiet-by-construction namespace is judged by its NODE, so wire it to
        # the heartbeat receiver now; the probe resolves the publisher lazily
        # because the node is not known until the first message arrives.
        ns.attach_node_liveness(lambda n=name: self._namespace_node_is_alive(n))
        self._namespaces[name] = ns
        logger.debug(f"Registered namespace '{name}' ({engine.engine_type}, {scope.value}, mode={mode})")
        return ns

    def get_namespace(self, name: str) -> Namespace | None:
        """Get a namespace by name. Returns None if not registered."""
        return self._namespaces.get(name)

    # --- THE FRESHNESS RECEIVER  [D4] / [SPEC:CXC-FRESHNESS] --------------- #

    @property
    def _heartbeat_rx(self):
        """The node-liveness receiver, now OWNED by the default LIVENESS plugin
        ([CXC-CS-EXTRACTION-INVENTORY]). Exposed as a property so the kernel's
        single-namespace freshness read-path (`note_heartbeat`, `node_is_alive`'s
        fallback, `_dispatch_freshness`, `status`) consults the same object
        unchanged — the receiver moved out of the kernel, not the read-path."""
        return self._require_engine("_liveness_engine", "liveness").receiver

    def _require_engine(self, attr: str, plugin: str):
        """The engine a delegating method needs, or a RuntimeError that names
        the default plug-in this bus was built without. Better than the
        AttributeError on None the caller would otherwise get."""
        eng = getattr(self, attr, None)
        if eng is None:
            raise RuntimeError(
                f"bus {self.bus_id!r} was built without the {plugin!r} default "
                f"plug-in (default_plugins={list(self.default_plugins)})")
        return eng

    def note_heartbeat(self, node: str, interval_s: float | None = None) -> None:
        """Record a liveness beat from `node`.

        ⛔ THE HALF THAT WAS NEVER BUILT. `publish_heartbeat` shipped alone and
        said so in its own docstring; beats went out, arrived, and nothing
        counted them. This is what counts them.
        """
        self._heartbeat_rx.note(node, interval_s)

    def node_is_alive(self, node: str) -> bool:
        """Whether `node` has beaten within 3x its declared interval.

        A node never heard from is NOT alive — see `HeartbeatReceiver.is_alive`
        for why the opposite default is the dangerous one.

        THE ORACLE HOOK: when a liveness plugin has claimed the seam, the verdict
        defers to it; unset, the kernel's built-in receiver answers, so behavior
        is unchanged until the plugin loads.

        ⛔ SELF IS EXCLUDED FROM THE HEARTBEAT-DERIVED VERDICT. My OWN node's liveness is "am I
        running" — the default liveness plugin being live means this node is
        alive — NOT the receipt of a beat I just emitted. Answering my own id
        from my own beat is circular, and worse, a self-beat can MASK a dead
        same-`bus_id` peer or inflate fleet counts. The receive-side filter in
        `_dispatch_freshness` keeps my own id OUT of the receiver so a self-beat
        (or a same-id peer's beat) never pollutes it; here the fallback answers
        my own id from process liveness instead. A richer ORACLE, when set,
        still decides everything — including self — so this rule lives only on
        the fallback path.
        """
        if self._liveness_oracle is not None:
            return self._liveness_oracle(node)
        if node == self.bus_id:
            return self._self_is_alive()
        return self._heartbeat_rx.is_alive(node)

    def _self_is_alive(self) -> bool:
        """D2's answer to `node_is_alive(self.bus_id)`: am I RUNNING?

        Two conditions, both required — a node is its OWN liveness only while it
        is actually up:
          * the bus is RUNNING (`is_clock_running`: set by `start()`, cleared
            by `stop()`), so a STOPPED node reports itself DEAD — not
            sticky-alive; AND
          * the default liveness engine is INSTALLED (its lifecycle hooks are
            attached), so a node whose liveness plugin was torn down
            (`uninstall` / `LivenessPlugin.stop`) reports itself DEAD too.
        Either teardown flips this False — D2's "am I running" intent. The
        earlier `_liveness_engine is not None` proxy was sticky-True for the
        object's whole lifetime and survived BOTH shutdowns, which is the bug
        first-bringup reproduced live. Restart is left at pre-existing
        behaviour: a re-`start()`ed bus re-acquires the clock and reads True
        again, a natural consequence, not a policy decided here.
        """
        eng = self._liveness_engine
        return (self.is_clock_running
                and eng is not None
                and eng.is_installed)

    def _namespace_node_is_alive(self, namespace: str) -> bool:
        """Is the node that publishes `namespace` still beating?

        ⛔ NO ATTRIBUTED PUBLISHER MEANS NO VERDICT, AND NO VERDICT MEANS ALIVE.
        A locally-published namespace, or one whose envelope carried no `src`,
        has no node to condemn — and condemning it anyway would mark every
        in-process namespace dead the moment this mechanism shipped. The
        heartbeat can only ever REMOVE confidence from a namespace whose
        publishing node we positively identified and then positively lost.
        """
        node = self._ns_publisher.get(namespace)
        if node is None or node == self.bus_id:
            return True
        return self.node_is_alive(node)

    def _dispatch_freshness(self, message: BusMessage) -> None:
        """Feed an INBOUND message to the receiver.

        Two jobs, and they are separate on purpose:

        1. A HEARTBEAT feeds the node monitor. Its payload carries the
           publisher's own `interval_s`, so the timeout is derived from what the
           publisher DECLARED rather than from a configured copy of it here —
           the second copy being the thing that eventually disagrees.

        2. ANY message attributes its namespace to its source node. That
           attribution is what lets a quiet-by-construction namespace be judged
           by its node's heartbeat instead of by a timeout that would fire the
           moment David stopped moving the throttle.
        """
        src = getattr(message, "source", "") or ""
        ns_name = getattr(message, "namespace", "") or ""

        if getattr(message, "type", None) is MessageType.HEARTBEAT:
            val = getattr(message, "value", None)
            node = src
            interval = None
            if isinstance(val, dict):
                # `val.node` is authoritative over the envelope's `src`: the
                # payload carries it precisely because some downstream
                # projections drop `src`, and a liveness record that loses its
                # subject is worse than absent.
                node = val.get("node") or src
                interval = val.get("interval_s")
            # ⛔ EXCLUDE SELF from the
            # receiver. A beat naming MY own `bus_id` — whether it is my own
            # emission handed back by a broadcast transport, or a genuinely
            # DISTINCT peer that happens to share my id — must never be counted
            # here. Counting it makes my own liveness circular AND, worse, lets
            # my steady self-beat MASK a dead same-`bus_id` peer: the record for
            # that shared id would read FRESH off my beat while the real peer is
            # gone. My own id is answered separately by `_self_is_alive`.
            # A bus built without the liveness plug-in has no receiver; the
            # beat is still dispatched to subscribers like any message.
            if (node and node != self.bus_id
                    and self._liveness_engine is not None):
                self._heartbeat_rx.note(node, interval)
            return

        if ns_name and src:
            self._ns_publisher[ns_name] = src

    # --- Freshness classes — David's addition to D4 ------------------------ #

    def register_freshness_class(self, name: str,
                                 members: list[str]) -> FreshnessClass:
        """Declare a named group that must ALL be fresh together.

        David, ratifying D4: "or a simple grouping of semantic messages that
        must all have a specific value within the bounding window defined as a
        class." Age is the MAX of the members' ages and the class is unknown if
        ANY member is — D4b's derived-value rule, made nameable.
        """
        fc = FreshnessClass(name, members, bus=self)
        self._freshness_classes[name] = fc
        return fc

    def freshness_class(self, name: str) -> FreshnessClass | None:
        return self._freshness_classes.get(name)

    @property
    def freshness_classes(self) -> dict[str, FreshnessClass]:
        return dict(self._freshness_classes)

    def freshness_report(self) -> dict:
        """Every declared namespace's verdict, every node, every class.

        ⛔ THIS INSTRUMENT CAN REPORT FAILURE. A freshness monitor that only
        ever renders green is not an instrument — so this reports the STALE and
        NODE_SILENT verdicts as first-class rows rather than omitting them, and
        it reports UNDECLARED separately from FRESH so "nothing is wrong" can
        never be confused with "nothing was checked".
        """
        namespaces = {
            name: ns.freshness_status()
            for name, ns in self._namespaces.items()
            if ns.cadence is not Cadence.UNDECLARED
        }
        undeclared = [n for n, ns in self._namespaces.items()
                      if ns.cadence is Cadence.UNDECLARED]
        return {
            "namespaces": namespaces,
            "undeclared_count": len(undeclared),
            "nodes": self._heartbeat_rx.nodes(),
            "classes": {n: c.to_dict()
                        for n, c in self._freshness_classes.items()},
            "stale": [n for n, s in namespaces.items()
                      if s["verdict"] in ("stale", "node_silent",
                                          "never_received", "wire_unknown")],
        }

    def ensure_namespace(self, name: str, engine_config: str | dict = "json",
                         label: str | None = None,
                         scope: Scope = Scope.AUTO,
                         event_max_age_s: float | None = None) -> Namespace:
        """Get or create a namespace.

        An explicit (non-AUTO) *scope* pins the namespace's scope even when
        it was auto-created earlier (e.g. by a widget self-subscription):
        a scene-declared `scope: global` must win over the has-local-
        subscribers heuristic in _resolve_scope (DP-CIO-5).  We only upgrade
        an AUTO namespace — an already-explicit scope is left untouched so a
        later ensure() can never silently override a deliberate declaration.

        AUTO-CREATE DEFAULT IS ``json``, NOT ``binary`` (2026-08-08, Phase 2a
        step 0 of the bus-connection collapse).  This is the CREATE-ON-DEMAND
        path — it fires exactly when nobody DECLARED the namespace — and a
        2-value engine is the wrong guess for an undeclared namespace in every
        case, not merely an unlucky one.  ``binary`` here rejected a float, a
        dict, a string, and an int alike:

            publish_state("self/context", 0.203)
            -> ValueError: Invalid value '0.203' for binary engine. Valid: ['off','on']

        That single line is why 17 of the console's 18 data sources bypassed the
        bus API entirely and hand-rolled raw paho — which is the root of the 20-connections-from-one-process
        vestige this phase exists to remove.

        WHY ``json`` AND NOT AN INFERRED ENGINE.  Inferring from the first value
        looks smarter and is a trap: ``ContinuousEngine`` is clamped to 0-255, so
        a namespace whose first value happened to be ``42`` would silently start
        REJECTING a later token count of ``475000``.  That converts a loud
        startup error into an unpredictable mid-run one — strictly worse, and
        exactly the silent-failure class this work is eliminating.  The principle
        instead: **validation is opt-in via DECLARATION.**  Declare a namespace
        and you get its engine's guarantees; auto-create one and you get a
        permissive engine, because nobody stated an intent to enforce.

        Explicit ``register_namespace()`` keeps its own ``binary`` default —
        untouched, so a caller that deliberately asks for the old behavior still
        gets it, and every already-declared namespace is completely unaffected.
        """
        if name not in self._namespaces:
            return self.register_namespace(name, engine_config, label=label,
                                           scope=scope,
                                           event_max_age_s=event_max_age_s)
        if event_max_age_s is not None:
            from composebus.namespace import check_positive_seconds
            check_positive_seconds(event_max_age_s, "event_max_age_s")
        ns = self._namespaces[name]
        if event_max_age_s is not None:
            ns.event_max_age_s = event_max_age_s
        if label and not ns.label:
            ns.label = label
        if scope != Scope.AUTO and ns.scope == Scope.AUTO:
            ns.scope = scope
        return ns

    def declare_command(self, name: str, scope: Scope = Scope.AUTO,
                        expiry_s: float | None = None, *,
                        keeps_value: bool | None = None) -> Namespace:
        """Declare `name` a COMMAND: an instruction to act, not a fact to know
        ([CXC-CBK-COMMAND-NAMESPACE]). Creates the namespace if need be (json
        engine; an explicit `scope` pins it like `ensure_namespace`).

        The kernel then carries the rule, once: every outgoing message of it is
        stamped `retain = False` (`_resolve_send_marks`), a retained copy
        arriving on it is dropped and counted before any subscriber
        (`_drops_retained_command`), and every transport is told to forget what
        it may already keep for replay (`Transport.do_not_retain`), so a
        declaration made AFTER a first publish also stops the reconnect
        re-assert. Idempotent. Declare it BEFORE subscribing: a consumer that
        subscribes first is handed the retained copy before it declares.
        A command is only ever declared, never un-declared.

        `expiry_s` (composebus 0.1.6, [REQ-BRIDGE-DECLARE-COMMAND-EXPIRY]):
        a positive number of seconds, held as `Namespace.expiry_s`; zero, a
        negative number or a non-number raises ValueError. A local publish on
        the namespace then carries `ttl_ms = max(1, int(expiry_s * 1000 +
        0.5))` unless its publisher set one. None (the default) leaves an
        expiry already declared unchanged, and a command with none never
        expires by age.

        `keeps_value=False` (request/reply, contract 0.7 of compose-plugins,
        [REQ-REQREP-COMMAND-NAMESPACES]): for publishes made one after another,
        none from inside a subscriber and none from another thread during a
        publish, on a namespace this call creates (json engine), a value
        published on the namespace is handed to its subscribers (exact, pattern
        and on_message); afterwards the namespace holds no value (`get_state`
        reads None), also when an exact subscriber raises (the raise reaches
        the publisher, as for any namespace), and a subscriber that comes later,
        exact or pattern, is given none of them: nothing when it subscribes and
        None as `old` at the next publish (tests/test_command_keeps_no_value.py).
        The known exception: `message_log` (the bus's last 1,000 messages, a
        public property) still holds the values. Known exceptions of the
        reset, measured: the value None (the engine's default) reaches the
        pattern and on_message subscribers but no exact subscriber, and on a
        namespace registered first with another engine so does a value equal
        to that engine's default (binary: 'off', a continuous engine: 0); the
        value is held while the subscribers run, so a subscriber that publishes
        another value on the same name hands an exact subscriber the first
        value as `old`, an equal value published so is not handed to an exact
        subscriber a second time, a reader on another thread reads the value with
        `get_state` meanwhile, and an equal value that another thread publishes
        meanwhile reaches no exact subscriber; after UNKNOWN is published
        `get_state` reads UNKNOWN until the next publish; a namespace registered
        first with another engine is reset to that engine's default, not None
        (binary: 'off'); each send of a critical write
        (`CriticalAckOrigin.publish_critical`), its retries included, reaches
        an exact subscriber as a new value, so an exact subscriber that
        actuates acts once per send or retry: a name that drives an actuator
        should not be declared keeps_value=False; over MQTT, "once per send or
        retry" on the receiver holds on a broker that offers subscription
        identifiers (mosquitto does), and on one that offers none every copy is
        for every subscription (the documented fallback), so where the
        receiver's subscriptions overlap the name (an exact name beside a
        pattern over it, or '*') its exact subscriber is called once per
        matching subscription for each send or retry. Other cases are not
        specified. The declaration, like `command`, is never taken back. None
        (the default) leaves the namespace as it is; True raises ValueError, as
        a value once dropped can't be kept again."""
        if expiry_s is not None:
            from composebus.namespace import check_positive_seconds
            check_positive_seconds(expiry_s, "expiry_s")
        if keeps_value is not None and keeps_value is not False:
            raise ValueError(f"keeps_value {keeps_value!r}: only False can be declared, "
                             "for a command whose namespace holds no value after a "
                             "publish (get_state reads None)")
        ns = self.ensure_namespace(name, scope=scope)
        ns.command = True
        if keeps_value is False:
            ns.keeps_value = False
            ns.state_engine.reset()
        if expiry_s is not None:
            ns.expiry_s = expiry_s
        self._tell_transports_not_to_retain((name,))
        return ns

    def _tell_transports_not_to_retain(self, names) -> None:
        """`Transport.do_not_retain` for each of `names`, on every connector. Also
        run by `start()` for every command declared so far, so a transport
        attached AFTER the declaration is told too."""
        for connector in (*self._local_connectors, *self._external_connectors):
            forget = getattr(connector, "do_not_retain", None)
            if forget is not None:
                for name in names:
                    forget(name)

    @property
    def namespaces(self) -> dict[str, Namespace]:
        """All registered namespaces."""
        return dict(self._namespaces)

    @property
    def global_transport(self):
        """The global (external, e.g. MQTT) transport binding, or None when
        this bus has no external leg.  Exposed so a render-side widget can
        read link health (``transport.is_connected``) without reaching a
        private attribute (used by the Intelligence Console's live-dot)."""
        return self._global

    # --- Module Management ---

    def register_module_hook(self, hook: Callable[[Module], None]) -> None:
        """Register a `hook(module)` fired when a module is registered. This is
        how the DISCOVERY plugin observes registrations WITHOUT the kernel owning
        the `_bus/discovery` announce."""
        self._module_hooks.append(hook)

    def register_module(self, module: Module):
        """Register a module on the bus."""
        self._modules[module.module_id] = module
        module.attach(self)
        # Module DISCOVERY announce is SHED to the discovery plugin, fired here
        # via the registration hook at the exact site the kernel used to send
        # `_bus/discovery` itself.
        for hook in self._module_hooks:
            try:
                hook(module)
            except Exception as exc:
                logger.error(f"Module hook error for '{module.module_id}': {exc}")
        logger.info(f"Module '{module.module_id}' ({module.role}) registered")

    def unregister_module(self, module_id: str):
        """Unregister a module from the bus."""
        if module_id in self._modules:
            self._modules[module_id].detach()
            del self._modules[module_id]

    # --- Publishing ---

    def publish_state(self, namespace: str, value: Any, source: str = ""):
        """Publish a state change to a namespace.

        The namespace's state engine validates and stores the value.
        All subscribers are notified.
        """
        self._publish_state(namespace, value, source)

    def publish_entry(self, msg: BusMessage, transport_id: str) -> None:
        """Publish a FOREIGN frame that a host puts on this bus on another
        party's behalf (a plug-in child's frame), so it is stamped like an
        arrival ([REQ-BUS-PUBLISH-ENTRY]; [REQ-BUS-ARRIVAL-STAMP]).

        It runs EXACTLY the local publish path of `msg`'s type
        (`publish_state` for STATE, `publish_event` for EVENT, with `msg`'s
        namespace, value or event type and data, and source): the publish
        whitelist, the namespace's engine and subscribers, every connector of
        the routed scope-class (global ones included, so the frame reaches the
        wire as a local publish does), the message log and the post-publish
        hooks. With ONE difference: every LOCAL delivery (each local
        connector, the message log and every on_message callback, and so an
        actuation guard) sees a copy with `arrived_via = transport_id` and
        `via_gateway` False. What a global or remote connector is handed
        carries arrived_via "" (and the wire never carries arrived_via).

        `transport_id` must be a transport attached to this bus (in the
        attachment registry), or this raises ValueError and publishes nothing:
        a guard finds the entry's consent under that id. A message type other
        than STATE or EVENT raises ValueError: a host replays only those."""
        if transport_id not in self._attachments.transports:
            raise ValueError(
                f"publish_entry: transport_id {transport_id!r} is not attached "
                f"to bus {self.bus_id!r}; attach the entry's transport first")
        if msg.type == MessageType.STATE:
            self._publish_state(msg.namespace, msg.value, msg.source,
                                entry_id=transport_id)
        elif msg.type == MessageType.EVENT:
            self._publish_event(msg.namespace, msg.event_type,
                                dict(msg.data or {}), msg.source,
                                entry_id=transport_id)
        else:
            raise ValueError(
                f"publish_entry: a {msg.type.name} message cannot be published "
                f"through a host; only STATE and EVENT")

    def _publish_state(self, namespace: str, value: Any, source: str = "",
                       entry_id: str | None = None):
        # Resolve dynamic namespaces
        resolved_ns = self._resolve_namespace(namespace)

        ns = self.ensure_namespace(resolved_ns)

        # BP-EXT-ACCESS: enforce publish whitelist
        if not ns.check_publish_access(source):
            logger.warning(f"Publish denied: '{source}' not authorized for '{resolved_ns}'")
            return

        # `old` IS read through the freshness gate, deliberately: a namespace
        # coming back from STALE has genuinely changed from UNKNOWN to a value,
        # and subscribers need that edge — it is the moment the glass may stop
        # showing a staleness treatment.
        old = ns.value
        # ⛔ `new` IS NOT. Re-reading `ns.value` here would push the value it
        # just accepted back through the expiry check before transmitting it,
        # and for a quiet-by-construction namespace whose NODE is currently
        # marked silent that check answers UNKNOWN — so this bus would publish
        # UNKNOWN over the wire for a value it had in its hand, one line
        # earlier. A publisher reports WHAT IT SENT; only a RECEIVER applies a
        # freshness verdict, which is the whole shape of D4.
        new = ns.publish_state(value, source=source)
        self._notify_pattern_subs(resolved_ns, new, old)

        # Send bus message
        msg = BusMessage(
            namespace=resolved_ns,
            type=MessageType.STATE,
            value=new,
            source=source,
            scope=self._resolve_scope(ns),
            sequence=self._next_seq(source, resolved_ns),
        )
        if entry_id is None:
            sent = self._send_message(msg)
        else:
            sent = self._send_message(msg, entry_id=entry_id)
        # The local view the connectors got; `msg` when a wrapper of `_send_message`
        # returns nothing (the subscribers above were told already, either way).
        self._notify_receipt_subs(sent if sent is not None else msg)

        # REACTIVE BINDINGS (DP-CIO-10) now run through the POST-PUBLISH HOOKS —
        # the default state_manager engine is registered as one, fired at the
        # SAME site the baked-in `_evaluate_bindings` used to run. The kernel no
        # longer derives target values itself ([DX-CONNECTOR-FORWARDS-NEVER-
        # TRANSFORMS]).
        for hook in self._post_publish_hooks:
            try:
                hook(resolved_ns, new)
            except Exception as exc:
                logger.error(f"Post-publish hook error on '{resolved_ns}': {exc}")

    def publish_event(
        self, namespace: str, event_type: str, data: dict | None = None, source: str = ""
    ):
        """Publish a one-shot event."""
        self._publish_event(namespace, event_type, data, source)

    def _publish_event(self, namespace: str, event_type: str,
                       data: dict | None = None, source: str = "",
                       entry_id: str | None = None):
        resolved_ns = self._resolve_namespace(namespace)
        ns = self._namespaces.get(resolved_ns)
        if ns:
            ns.publish_event(event_type, data, source=source)

        msg = BusMessage(
            namespace=resolved_ns,
            type=MessageType.EVENT,
            source=source,
            event_type=event_type,
            data=data or {},
            scope=self._resolve_scope(ns) if ns else "auto",
            sequence=self._next_seq(source, resolved_ns),
        )
        if entry_id is None:
            self._send_message(msg)
        else:
            self._send_message(msg, entry_id=entry_id)

    def forward(self, msg: BusMessage, dst_ns: str) -> None:
        """Publish `msg` on this bus under `dst_ns` as a LOCAL publish: the
        republish of the bus bridge, which comes in a later version
        ([REQ-BUS-FORWARD]).

        Keeps `source`, `sequence` (forward assigns no number of this bus),
        `scope` and `gw` as the caller gives them, and carries every other
        envelope and payload field unchanged, `ttl_ms` included (forward does
        not stamp one). Drops the legacy `data["relayed"]` mark. The arrival
        flags are never carried: the copy leaves with arrived_via "" and
        via_gateway False. The copy takes this bus's receive timestamp. Like
        every local publish it calls every on_message callback synchronously
        on the calling thread before it returns. `msg` itself is not written.
        """
        out = copy.copy(msg)
        out.namespace = dst_ns
        data = dict(msg.data) if msg.data else {}
        data.pop("relayed", None)
        out.data = data
        out.arrived_via = ""
        out.via_gateway = False
        out.loopback_token = None
        reset_delivery_marks(out)
        out.timestamp = time.time()
        ns = self.ensure_namespace(dst_ns)
        if not ns.check_publish_access(out.source):
            logger.warning(f"Forward denied: '{out.source}' not authorized for '{dst_ns}'")
            return
        new = _MISSING
        if out.type == MessageType.STATE:
            old = ns.value
            new = ns.publish_state(out.value, source=out.source)
            out.value = new
            self._notify_pattern_subs(dst_ns, new, old)
        elif out.type == MessageType.EVENT:
            ns.publish_event(out.event_type, out.data, source=out.source)
        self._send_message(out, stamp_ttl=False)
        if new is not _MISSING:
            for hook in self._post_publish_hooks:
                try:
                    hook(dst_ns, new)
                except Exception as exc:
                    logger.error(f"Post-publish hook error on '{dst_ns}': {exc}")

    def publish_log(self, namespace: str, value: Any, source: str = ""):
        """Publish a log entry to a log-mode namespace (BP-EXT-LOG).

        SHED to the default LOG plugin ([CXC-CS-EXTRACTION-INVENTORY]) — but this
        STAYS a callable bus method delegating to the engine, so `app.py` and the
        module log helpers keep working byte-for-byte (behavior-preservation over
        a purer 'publish to the log namespace directly' shape)."""
        return self._require_engine("_log_engine", "log").publish_log(
            namespace, value, source)

    # NOTE: `publish_critical` / `publish_ack` — the critical/ACK FRAME-STAMP
    # helpers — used to live here. They are transport QoS, not bus-core, and
    # moved BESIDE their retry machinery in `peer/critical.py`
    # (`stamp_and_send_critical` / `stamp_and_send_ack`), which was their only
    # caller. The kernel
    # keeps only the generic `send_message` seam they now use.

    # --- Subscribing ---

    def subscribe(self, namespace: str, callback: Callable):
        """Subscribe to state changes on a namespace.

        Callback signature: (namespace_name: str, new_value: Any, old_value: Any)

        An EXACT name only, and called only when the value CHANGED
        ([CXC-PS-DELIVERY]). A name with a ``*`` raises ``ValueError``
        ([CXC-PS-NO-SILENT-SUBSCRIBE]): use ``subscribe_pattern``; so does a ``#`` or ``+``.

        A LATER SUBSCRIBER (see ``subscribe_receipts``) is handed nothing at the
        join: its first call is the next change. A caller that wants the current
        value reads ``get_state``.

        -> False: the bus hands this subscriber no value at the join.
        """
        require_exact_name(namespace, "subscribe")
        ns = self.ensure_namespace(namespace)
        ns.subscribe(callback)
        # Also subscribe on transports so they deliver messages for this namespace
        for connector in (*self._local_connectors, *self._external_connectors):
            connector.subscribe(namespace, lambda msg: None)
        return False

    def subscribe_events(self, namespace: str, callback: Callable):
        """Subscribe to events on a namespace.

        Callback signature: (namespace_name: str, event_type: str, data: dict)

        An EXACT name only; log entries of a log-mode namespace arrive here too
        (event_type "log_entry"). A name with a ``*`` raises ``ValueError``
        ([CXC-PS-NO-SILENT-SUBSCRIBE]). Events and log entries never reach a
        pattern subscriber; a family of them is read through ``on_message``
        ([CXC-PS-DELIVERY]).
        """
        require_exact_name(namespace, "subscribe_events")
        ns = self.ensure_namespace(namespace)
        ns.subscribe_events(callback)
        # Subscribe on transports so they deliver messages for this namespace
        for connector in self._external_connectors:
            connector.subscribe(namespace, lambda msg: None)

    def subscribe_receipts(self, name: str,
                           callback: Callable[[BusMessage], None]) -> bool:
        """Call ``callback(message)`` with the ``BusMessage`` of a STATE receipt on
        the exact name ``name``, also when the value equals the last one
        ([REQ-BUS-RECEIPT-SUBSCRIPTION]).

        Heard, each covered by a test: a local ``publish_state``; a transport
        delivery with no ``delivered_for`` mark, and one for the exact name from a
        transport that marks its copies, both to a connector attached before this
        call; one for the exact name from a transport that marks its copies, to a
        connector attached after this call (composebus 0.1.8: the attach tells
        the connector the name). Known not to be heard: ``forward()``; the peer
        module's ``publish_critical`` and its retries; a STATE for a name whose
        change subscriber raises. Other paths are not specified in 0.1.7.

        For an INSTRUCTION, which acts each time it is sent: ``subscribe`` stays on
        change only and ``subscribe_pattern`` keeps its contract ([CXC-PS-DELIVERY]).
        It runs after the retained-command drop, so a retained copy on a declared
        command never reaches it; declare the command BEFORE this call. A ``*``, ``#``
        or ``+`` raises ``ValueError`` ([CXC-PS-NO-SILENT-SUBSCRIBE]).

        A LATER SUBSCRIBER, one that joins a name already subscribed on the bus
        (a second consumer, or one that returns after ``unsubscribe_receipts``),
        is handed nothing by the bus at the join: it gets the deliveries from its
        subscription on. Over MQTT the broker sends it nothing either: the
        transport subscribes each broker filter once per connection. A caller
        that wants the current value reads ``get_state``, the last value this
        bus accepted.

        -> False: the bus hands this subscriber no value at the join.
        """
        require_exact_name(name, "subscribe_receipts")
        self.ensure_namespace(name)
        self._receipt_subs.setdefault(name, []).append(callback)
        for connector in (*self._local_connectors, *self._external_connectors):
            connector.subscribe(name, lambda msg: None)
        return False

    def unsubscribe_receipts(self, name: str,
                             callback: Callable[[BusMessage], None]) -> None:
        """Remove one ``subscribe_receipts`` callback; an unknown one is a no-op. The
        connectors keep the name (harmless surplus traffic, as for ``unsubscribe_pattern``)."""
        try:
            self._receipt_subs.get(name, []).remove(callback)
        except ValueError:
            pass

    def _notify_receipt_subs(self, message: BusMessage) -> None:
        for cb in list(self._receipt_subs.get(message.namespace, ())):
            try:
                cb(message)
            except Exception as e:
                logger.error(f"Receipt subscriber error ({message.namespace}): {e}")

    def subscribe_pattern(self, pattern: str, callback: Callable):
        """Subscribe to state changes on EVERY namespace matching a
        trailing-glob pattern ([CXC-FL-PATTERN]) — including namespaces
        that first appear after this call.

        Callback signature: (namespace_name: str, new_value: Any, old_value)
        — the actual matching namespace is passed, so a family subscriber
        knows which member spoke.  The callback fires on every matching
        publish (old may equal new: liveness, not just change — discovery
        needs the pulse). `old` is the value this pattern's subscribers last
        saw for that name, also where another subscription's copy of the
        publish set the name first (see `_notify_pattern_subs`).  STATES ONLY: an event or a log entry never reaches
        a pattern subscriber, and an exact name given here (no glob) keeps the
        on-change contract of ``subscribe`` ([CXC-PS-DELIVERY]).

        Pattern language: 'prefix/*' (the prefix and its whole subtree) or
        '*' (everything).  Anything else raises ValueError — this is a
        deliberate bus-semantics boundary (ESCALATED addition, see the
        [SPEC:CXC-FLOW] change record; awaiting ratification).

        Transports that can subscribe broadly do (MQTT maps 'prefix/*' to
        its native '#' wildcard), so matching EXTERNAL traffic arrives even
        for namespaces this bus never registered.

        A LATER SUBSCRIBER of a pattern a connector already holds is handed
        nothing at the join (see ``subscribe_receipts``).

        -> False: the bus hands this subscriber no value at the join.
        """
        validate_pattern(pattern)
        if not is_pattern(pattern):
            # exact name: plain subscription semantics, one mechanism
            return self.subscribe(pattern, callback)
        with self._pattern_lock:
            if not any(p == pattern for p, _cb in self._pattern_subs):
                self._forget_pattern_old(pattern)
            self._pattern_subs.append((pattern, callback))
            for transport in self._external_connectors:
                sub = getattr(transport, "subscribe_pattern", None)
                if sub is not None:
                    sub(pattern)
        return False

    # --- Foreign channels (peer protocols on the same substrate) --------- #
    # [SPEC:CXC-SOURCES-ON-BUS] [CXC-SOB-THESIS], extended 2026-08-11. The full
    # argument lives on `Transport.send_foreign`; the short version is that
    # three modules relay `compose_projects/intelligence/<id>/{in,out}` — the composeio-channel
    # MCP's OWN wire, a bare topic with a bare payload — and `publish_state`
    # cannot express that without changing the wire. These two methods are how
    # a module reaches a peer protocol WITHOUT importing paho, building a
    # client, or running a second network loop.
    #
    # They are on the BUS, not on the transport, so a caller never holds a
    # transport object. `bus.global_transport` is a status accessor; a module
    # that reached through it to call `send_foreign` would have re-forked the
    # substrate choice, which is the defect, not the fix.

    def publish_foreign(self, channel: str, payload, *, qos: int = 1) -> bool:
        """Carry *payload* to a FOREIGN *channel* over the global transport.

        Returns True iff the transport carried it. A `composeio/...` channel
        RAISES (`Transport._reject_composeio_channel`) — that address belongs
        to `publish_state`, and hand-framing it here is the bypass this whole
        arc removed.

        NO LOCAL LEG, deliberately. A foreign channel is not a namespace: it
        has no state engine, no scope, and no local subscribers. Delivering a
        copy in-process would invent a second, un-typed message path alongside
        the one the bus already owns.
        """
        if self._global is None:
            logger.error(
                "no global transport — foreign frame to %r NOT DELIVERED. "
                "This bus is local-only; the peer protocol is dark.", channel)
            return False
        # getattr, not a direct call: a duck-typed transport double (the test
        # suite is full of them) predates this seam and must degrade to the
        # same LOUD False as a real transport that cannot carry foreign
        # frames — never an AttributeError inside a message callback.
        send = getattr(self._global, "send_foreign", None)
        if send is None:
            logger.error(
                "transport %s has no send_foreign — foreign frame to %r NOT "
                "DELIVERED", type(self._global).__name__, channel)
            return False
        return bool(send(channel, payload, qos=qos))

    def subscribe_foreign(self, channel: str, callback: Callable) -> bool:
        """Receive FOREIGN traffic on *channel*; `callback(channel, payload_bytes)`.

        The payload arrives UNDECODED. A foreign protocol owns its encoding and
        the waist must not guess — `channel_bridge` relays JSON that may not be
        JSON and falls back to a replace-decoded string, and a bus that had
        already tried `json.loads` would have destroyed that distinction.
        """
        if self._global is None:
            logger.error(
                "no global transport — foreign channel %r will never deliver. "
                "This bus is local-only; the peer protocol is dark.", channel)
            return False
        sub = getattr(self._global, "subscribe_foreign", None)
        if sub is None:
            logger.error(
                "transport %s has no subscribe_foreign — foreign channel %r "
                "will never deliver", type(self._global).__name__, channel)
            return False
        return bool(sub(channel, callback))

    def unsubscribe_pattern(self, pattern: str, callback: Callable):
        """Remove a pattern subscription (transport-level wildcard stays —
        harmless surplus traffic; transports dedupe filters). The bus stops
        calling it; no transport is told, so a pattern subscribed again needs
        no new filter and is sent no retained copy."""
        with self._pattern_lock:
            try:
                self._pattern_subs.remove((pattern, callback))
            except ValueError:
                return
            if not any(p == pattern for p, _cb in self._pattern_subs):
                self._forget_pattern_old(pattern)

    def _forget_pattern_old(self, pattern: str) -> None:
        with self._pattern_old_lock:
            for key in [k for k in self._pattern_old if k[0] == pattern]:
                del self._pattern_old[key]

    def _notify_pattern_subs(self, namespace: str, new_value, old_value,
                             only: "frozenset | None" = None):
        """Call the pattern subscribers that match `namespace`; with `only`, just
        those whose pattern is in it (the subscriptions an arrived copy is for,
        `BusMessage.delivered_for`).

        `old` IS THE VALUE THE SUBSCRIPTION LAST SAW. Over overlapping
        subscriptions a transport hands one copy per subscription, and the copy
        for another subscription (an exact name, or a second pattern) may set
        the name first. A pattern it skipped keeps the value from before that
        copy, and is given it as `old` with its own next copy, so a change
        reaches it as (new, old), never as (new, new)."""
        if not self._pattern_subs:
            return
        olds: dict = {}
        for pattern, cb in list(self._pattern_subs):
            if not pattern_matches(pattern, namespace):
                continue
            if only is not None and pattern not in only:
                self._keep_pattern_old(pattern, namespace, old_value)
                continue
            if pattern not in olds:
                olds[pattern] = self._take_pattern_old(pattern, namespace, old_value)
            try:
                cb(namespace, new_value, olds[pattern])
            except Exception as e:
                logger.error(f"Pattern subscriber error ({pattern}): {e}")

    def _keep_pattern_old(self, pattern: str, namespace: str, old_value) -> None:
        """A copy changed `namespace` without reaching `pattern`: keep what the
        pattern last saw, unless an earlier skipped copy already kept it."""
        with self._pattern_old_lock:
            self._pattern_old.setdefault((pattern, namespace), old_value)

    def _take_pattern_old(self, pattern: str, namespace: str, old_value):
        """-> the `old` for `pattern`'s copy: what it last saw, if a skipped copy
        kept it, else `old_value` (the value the name held before this copy)."""
        with self._pattern_old_lock:
            return self._pattern_old.pop((pattern, namespace), old_value)

    def on_message(self, callback: Callable[[BusMessage], None]):
        """Subscribe to ALL bus messages (monitoring/debugging).

        EXACTLY ONE registration ([SPEC:CXC-PATSUB] [CXC-PS-EXACTLY-ONCE]).
        This used to ALSO call `self._local.subscribe_all(callback)`, while
        `_send_message` drove BOTH paths — `self._local.send(message)` fans out
        to the local wildcard subscribers, and the loop at the end of
        `_send_message` then walks `_on_message_callbacks`.  Every monitor saw
        every local publish TWICE, and `off_message` (which only ever removed
        the first registration) could not stop delivery at all.

        `_on_message_callbacks` is the surviving path, deliberately: it fires
        for every publish whether or not the local transport has been started,
        whereas `LocalTransport.send` returns early when it is not running — so
        the count stays 1 across the bus's whole lifecycle instead of being 1
        before `start()` and 2 after.
        """
        self._on_message_callbacks.append(callback)

    def message_callback_count(self) -> int:
        """How many on_message callbacks are registered now
        ([REQ-BUS-MESSAGE-CALLBACK-WALK])."""
        return len(self._on_message_callbacks)

    def off_message(self, callback: Callable[[BusMessage], None]):
        """Unsubscribe a callback previously registered with on_message()."""
        try:
            self._on_message_callbacks.remove(callback)
        except ValueError:
            pass  # Already removed

    # --- State Access ---

    def get_state(self, namespace: str) -> Any:
        """Get current value of a namespace."""
        ns = self._namespaces.get(namespace)
        return ns.value if ns else None

    # --- Bindings (DP-CIO-10) — SHED to the state_manager plugin ---------- #
    #
    # The reactive binding ENGINE moved to `composeio.plugins.state_manager`:
    # deriving a target value from a source
    # change is a TRANSFORM, and the kernel must never transform
    # ([DX-CONNECTOR-FORWARDS-NEVER-TRANSFORMS]). These are thin DELEGATING
    # shims to the default-loaded engine, kept so `bus.add_binding(...)` (and
    # config.py's binding wiring) work byte-for-byte as before.

    @property
    def _bindings(self) -> list:
        """The bindings list, now owned by the default state_manager engine.
        Read by `status()`; exposed as a property so the historical attribute
        keeps answering."""
        eng = self._binding_engine
        return [] if eng is None else eng.bindings

    def add_binding(self, source_ns: str, target_ns: str,
                    transform_config: list[dict] | None = None):
        """Add a simple sensor-to-actuator binding (delegates to state_manager)."""
        self._require_engine("_binding_engine", "state_manager").add_binding(
            source_ns, target_ns, transform_config)

    def add_compound_binding(self, config: dict):
        """Add a compound multi-source binding (delegates to state_manager)."""
        self._require_engine("_binding_engine", "state_manager").add_compound_binding(config)

    def add_event_binding(self, config: dict):
        """Add an event-triggered binding (delegates to state_manager)."""
        self._require_engine("_binding_engine", "state_manager").add_event_binding(config)

    # --- Selectors (DP-CIO-21) ---

    def set_selector(self, selector_ns: str, value: Any):
        """Update a selector value. Affects dynamic namespace resolution."""
        self._selector_values[selector_ns] = value
        # Also publish as a normal state change
        self.publish_state(selector_ns, value, source="selector")

    def _resolve_namespace(self, namespace: str) -> str:
        """Resolve dynamic namespace templates."""
        if sel.is_dynamic(namespace):
            return sel.resolve(namespace, self._selector_values)
        return namespace

    # --- Scope Resolution (DP-CIO-5) ---

    def _resolve_scope(self, ns: Namespace | None) -> str:
        """Resolve an AUTO scope against the transport topology.

        AUTO-RESOLVE IS A UNION, NOT A FIRST MATCH
        ([BP-NS-AUTO-RESOLVE], compliance item [BP-C3]).

        spec/01 §3.2 states the rule twice — once as the algorithm ("deliver
        locally AND continue to step 2 — local delivery does not prevent
        global") and once as a worked example ("a message to `office_lights`
        with a local subscriber AND a global transport is delivered both
        locally AND globally").

        This function used to return on the FIRST match::

            if ns.has_local_subscribers():
                return "local"          # <- and `_send_message` then skipped
            return "global"             #    the global transport entirely

        LOCAL DELIVERY IS UNCONDITIONAL in `_send_message` — `self._local.send`
        runs before any scope test — so `has_local_subscribers()` never
        ENABLED local delivery. Its only effect was to SUPPRESS the global
        copy. The test was pure harm: it dropped the other machine's traffic
        as an invisible side effect of something entirely unrelated, namely a
        local subscriber appearing. Nothing raised, nothing counted a drop,
        and the symptom reaching an operator was "the other machine sometimes
        doesn't see it" — intermittent, load-dependent and indistinguishable
        from a network fault. That is this fleet's worst failure class, so the
        CODE was fixed to match the spec rather than the spec rewritten to
        document the defect.

        WHAT THE RETURNED STRING NOW MEANS. It is the scope the message
        CARRIES on the wire, and per spec/01 §6.2.1 the resolved scope is what
        MQTT's `_topic_for` puts in `composeio/{scope}/{namespace}`. So an
        auto namespace that is crossing to the global transport must resolve
        `global`: resolving `local` while sending globally would publish onto
        `composeio/local/...`, where no global peer subscribes — the identical
        invisible non-delivery, one layer down.

        WHY THE `self._global` TEST AND NOT `is_connected`. A transport that
        exists but has not finished connecting QUEUES (see
        `MQTTTransport._pending`), and
        that queue is the whole reason a scene's startup burst is not lost.
        Gating on `is_connected` here would resolve those first messages
        `local` and discard exactly the traffic the queue exists to save.

        AUTO NEVER RESOLVES REMOTE (spec/01 §3.2 step 3): remote requires an
        explicit declaration, so auto-resolution cannot produce accidental
        cross-network traffic.
        """
        if ns is None:
            return "global"
        # An EXPLICIT declaration is always honored. Scope.LOCAL in particular
        # is a deliberate statement of confinement — the union below widens
        # AUTO only, because widening a declared local would be a privacy
        # regression wearing a bug fix's clothes.
        if ns.scope == Scope.LOCAL:
            return "local"
        if ns.scope == Scope.GLOBAL:
            return "global"
        if ns.scope == Scope.REMOTE:
            return "remote"
        # AUTO: local delivery already happened unconditionally, so the only
        # question left is whether a global transport exists to also carry it.
        return "global" if self._global is not None else "local"

    # --- Message Routing ---

    def _connectors_for(self, scope: str) -> list:
        """The external connectors that a message of this resolved scope is
        sent to. A local connector is sent every message, whatever its scope."""
        if scope in ("global", "auto"):
            return self._global_connectors
        return self._remote_connectors if scope == "remote" else []

    def _would_send_to(self, transport, ns: Namespace) -> bool:
        """True when a publish on `ns` now would be handed to `transport`: what
        a transport that also gives out current values (a peer hub's join index)
        asks, so that it gives out no name that a live publish would not."""
        external = self._connectors_for(self._resolve_scope(ns))
        return any(c is transport for c in (*self._local_connectors, *external))

    def send_message(self, message: BusMessage) -> None:
        """Route a PRE-BUILT envelope through the kernel's scope routing.

        The public seam for a QoS/protocol layer (e.g. the critical/ACK
        machinery in `peer/critical.py`) that frames its own envelope and needs
        the kernel only to ADDRESS and forward it — routing/addressing is
        legitimately the kernel's job, frame-stamping is not."""
        self._send_message(message)

    def _send_message(self, message: BusMessage, *, stamp_ttl: bool = True,
                      entry_id: str | None = None):
        """Route a message through appropriate transports based on scope.

        MULTI-ATTACH: every connector of the routed scope-class receives the
        message. `_remember_emitted` runs ONCE before the external group (its
        fingerprint is the message, not the connector), which is why a single
        echo is suppressed across all of them ([CXC-PS-NO-SELF-ECHO]).

        THE DO-NOT-HOLD AND DO-NOT-RETAIN MARKS are resolved HERE, once, from
        the namespace's declaration, for every connector class alike
        (`_resolve_send_marks`): a namespace declared `hold=False` stamps
        `message.hold = False`, and every transport with a hold queue drops such
        a message while disconnected; a command namespace stamps `retain =
        False`. A publisher's own mark on one message is kept; a declaration
        never turns it back on.

        composebus 0.1.6: every message through here is a LOCAL publish, so it
        leaves with arrived_via "" and via_gateway False whatever its publisher
        set, and carries this bus's loopback token, so the copy its own local
        connector hands back is neither stamped nor dispatched again
        ([REQ-BUS-ARRIVAL-STAMP]). A command namespace with an expiry stamps the
        first ttl_ms unless the publisher set one (not on `forward`).

        ON A COPY ([REQ-BUS-ARRIVAL-STAMP]): the caller's object is never written. A
        caller may hand over a message it received, stamped, from another bus
        (a naive relay calling send_message from an on_message callback); were
        the local-publish marks written onto that object in place, a later
        callback of the other bus would see it unstamped, looking native: the C1
        hole, by a shared object. So arrived_via, via_gateway, loopback_token,
        publish_ordinal, ttl_ms and the do-not-hold/do-not-retain marks are set
        on a shallow copy, as the incoming path's stamp already is. The delivery
        marks `delivered_for` and `for_bus`, which say what a copy is for on the
        bus that received it, are reset on that copy (`reset_delivery_marks`):
        what this bus sends is a new delivery for every subscriber of the next.

        `entry_id` (`publish_entry`, [REQ-BUS-PUBLISH-ENTRY]): every LOCAL
        delivery (the local connectors, the message log, the on_message
        callbacks) gets a second copy that differs only in arrived_via =
        entry_id and via_gateway False. Global and remote connectors get the
        plain local publish, as without it."""
        message = reset_delivery_marks(copy.copy(message))
        self._resolve_send_marks(message, stamp_ttl=stamp_ttl)
        message.arrived_via = ""
        message.via_gateway = False
        message.loopback_token = self._loopback_token
        message.publish_ordinal = self._next_publish_ordinal()
        local_view = message
        if entry_id is not None:
            local_view = copy.copy(message)
            local_view.arrived_via = entry_id
            local_view.via_gateway = False
        # Always deliver locally
        for connector in self._local_connectors:
            connector.send(local_view)

        # Route to the external connectors of its scope
        external = self._connectors_for(message.scope)
        if external:
            # Remember BEFORE the send: a synchronous transport (the in-process
            # peer link, a test double) can hand the echo back inside send(),
            # and a record written afterwards would arrive too late to suppress
            # it ([CXC-PS-NO-SELF-ECHO]).
            self._remember_emitted(message)
            for connector in external:
                connector.send(message)

        # Log
        self._message_log.append(local_view)
        if len(self._message_log) > self._log_limit:
            self._message_log = self._message_log[-self._log_limit:]

        # Notify bus-level monitors, synchronously on the publishing thread
        # ([REQ-BRIDGE-SYNCHRONOUS-LOCAL-DELIVERY]), walking a COPY of the list
        # taken as the walk starts ([REQ-BUS-MESSAGE-CALLBACK-WALK]).
        for cb in list(self._on_message_callbacks):
            try:
                cb(local_view)
            except Exception as e:
                logger.error(f"Message callback error: {e}")
        return local_view

    def _resolve_send_marks(self, message: BusMessage, *,
                            stamp_ttl: bool = True) -> None:
        """Stamp the delivery marks a namespace's declaration decides.

        THE DO-NOT-HOLD MARK: `hold=False` on the namespace.
        THE DO-NOT-RETAIN MARK: a command namespace is never kept for a late
        joiner or reasserted ([CXC-CBK-COMMAND-NAMESPACE]). The ONE place every
        outbound message passes, so no transport and no bridge carries a rule of
        its own."""
        ns = self._namespaces.get(message.namespace)
        if ns is None:
            return
        if not ns.hold:
            message.hold = False
        if ns.command:
            message.retain = False
            # THE FIRST ttl_ms ([REQ-BRIDGE-DECLARE-COMMAND-EXPIRY]): never 0
            # for a positive expiry; a publisher's explicit ttl_ms wins.
            if (stamp_ttl and ns.expiry_s is not None
                    and message.ttl_ms is None):
                message.ttl_ms = max(1, int(ns.expiry_s * 1000 + 0.5))

    def _drops_retained_command(self, ns: Namespace, msg: BusMessage) -> bool:
        """True (and counted, and said once per namespace) when `msg` is a retained
        copy on a command namespace: handed to us as a NEW message because we
        subscribed late or restarted, and never acted on
        ([CXC-CBK-COMMAND-NAMESPACE]). The ONE place every inbound delivery passes."""
        if not (ns.command and msg.retained):
            return False
        ns.retained_dropped += 1
        if ns.retained_dropped == 1:
            logger.warning(
                f"Retained copy of a command on '{msg.namespace}' dropped, not "
                f"acted on (from '{msg.source}': a publisher that did not declare "
                f"it a command, or a copy the broker still holds); further drops "
                f"on this namespace are counted in Namespace.retained_dropped")
        return True

    def _next_seq(self, source: str = "", namespace: str = "") -> int:
        """The next kernel seq for (source, namespace) on this bus: one 32-bit
        counter per pair ([REQ-SEQ-FIELD-AT-BRIDGE]), taken under a lock.

        IT NEVER EMITS 0 ([REQ-SEQ-FIELD-AT-BRIDGE]): a seq of 0 means "no sequence" to
        every receiver ([REQ-SEQ-RECEIVER-CHECK]), so at the 32-bit wrap the
        counter goes from 2^32-1 to 1, not to 0. A receiver reads the wrap as one
        "restart" ([REQ-SEQ-RECEIVER-CHECK])."""
        key = (source, namespace)
        with self._seq_lock:
            n = (self._seq_counters.get(key, 0) + 1) % SEQ_MODULUS or 1
            self._seq_counters[key] = n
        return n

    @property
    def seq_counter_pairs(self) -> int:
        """How many (source, namespace) seq counters this bus holds
        ([REQ-SEQ-FIELD-AT-BRIDGE]). They are NEVER evicted: an evicted pair would
        restart at 1 and hide loss, since its receiver would read "reordered".
        So the map grows with the bus's sources times its namespaces, and this
        count makes that growth observable (a watchdog can read it)."""
        with self._seq_lock:
            return len(self._seq_counters)

    # --- Bus time and late present_at (composebus 0.1.6) ------------------ #

    _wall_clock = staticmethod(time.time)
    _monotonic = staticmethod(time.monotonic)

    def _next_publish_ordinal(self) -> int:
        """The next bus-wide publish ordinal ([REQ-SEQ-FIELD-AT-BRIDGE]): 1, 2, 3 ...
        across every source and namespace of this bus. Never wraps."""
        with self._ordinal_lock:
            self._publish_ordinal += 1
            return self._publish_ordinal

    def bus_time(self) -> float:
        """The bus time, in the `_bus/time` base (unix seconds): this host's
        wall clock (`time.time()`) at full resolution, kept monotone
        ([REQ-PRESENT-AT-LATE]).

        WHY THE WALL CLOCK. present_at crosses a link unchanged only when the
        link declares clock_shared True, where the hosts are disciplined to one
        clock, so the wall clock IS the shared bus time; under "independent"
        present_at is removed before it acts. The `_bus/time` tick is not needed
        to measure lateness, and an estimate of tick plus elapsed time is
        not used. `_bus_time` (the last tick this bus published) is unchanged.

        IT NEVER DECREASES ([REQ-PRESENT-AT-LATE]): it returns the larger of the
        wall clock and the last value it returned, so a wall clock set back
        holds bus time still instead of moving it backwards; a lateness measured
        across such a step would be wrong, and an ordering by bus time broken."""
        computed = self._wall_clock()
        with self._bus_time_lock:
            last = self._bus_time_returned
            if last is not None and computed < last:
                return last
            self._bus_time_returned = computed
        return computed

    def _note_present_at(self, msg: BusMessage) -> None:
        """Count a message that arrived after its present_at, per (source,
        namespace) ([REQ-PRESENT-AT-LATE]). The message is acted on at once all
        the same: nothing is dropped or held."""
        present_at = getattr(msg, "present_at", None)
        if present_at is None:
            return
        lateness = self.bus_time() - present_at
        if lateness <= 0:
            return
        key = (getattr(msg, "source", "") or "", msg.namespace)
        with self._late_lock:
            count, _ = self._late_present_at.pop(key, (0, 0.0))
            self._late_present_at[key] = (count + 1, lateness)
            while len(self._late_present_at) > LATE_PRESENT_AT_CAPACITY:
                self._late_present_at.popitem(last=False)
                self._late_present_at_evicted += 1

    @property
    def late_present_at(self) -> Mapping[tuple[str, str], tuple[int, float]]:
        """Read-only: (source, namespace) -> (late count, last lateness in
        seconds), at most 1024 pairs, least recently late evicted first
        ([REQ-PRESENT-AT-LATE])."""
        with self._late_lock:
            return MappingProxyType(dict(self._late_present_at))

    @property
    def late_present_at_evicted(self) -> int:
        """How many pairs the 1024 cap has evicted from `late_present_at`."""
        return self._late_present_at_evicted

    # --- Priority tiers: this bus's own table ([REQ-BUS-PRIORITY-TIER-TABLE])

    def register_namespace_priority(self, name: str, tier: int) -> int:
        """Add `tier` for `name` to THIS bus's table and return the tier in
        force for it here. A tier that is not an int from 0 to 7 raises
        ValueError; a name already in the table keeps its tier, never
        overwritten. Not seen by any other bus or by the module functions."""
        if (isinstance(tier, bool) or not isinstance(tier, int)
                or not 0 <= tier <= PRIORITY_MASK):
            raise ValueError(
                f"priority tier {tier!r} for {name!r} is outside 0..7 "
                f"([BP-WIRE-PRIORITY]); 0 is most urgent, 7 is bulk")
        with self._priority_lock:
            return self._priority_table.setdefault(name, tier)

    def priority_for_namespace(self, name: str) -> int:
        """The tier in this bus's table, else the module rule's. Never raises."""
        tier = self._priority_table.get(name)
        if tier is not None:
            return tier
        return _module_priority_for_namespace(name)

    def priority_for(self, name: str, mtype: MessageType) -> int:
        """MESSAGE_TYPE_PRIORITY first, then this bus's priority_for_namespace."""
        tier = MESSAGE_TYPE_PRIORITY.get(mtype)
        if tier is not None:
            return tier
        return self.priority_for_namespace(name)

    # --- Infrastructure Services (DP-CIO-17) ---
    #
    # `_bus/time` and `_bus/heartbeat` publishing SHED to the default TIME and
    # LIVENESS plugins ([CXC-CS-EXTRACTION-INVENTORY] extractions 2/3). The
    # engine code (resolution decision, node-naming payload, cadence-from-
    # declaration) lives in `composeio/plugins/time.py` and `.../liveness.py`.
    # `publish_heartbeat` STAYS a callable bus method delegating to the LIVENESS
    # engine, so existing callers (and the heartbeat test) keep working.

    def publish_heartbeat(self, node: str | None = None):
        """Publish one liveness beat (delegates to the liveness plugin).

        `node=None` is this bus's own beat, as before. `node="<id>"` is one
        PROXY beat for that node, in the same wire shape (envelope src and
        val.node both the given id)."""
        self._require_engine("_liveness_engine", "liveness").publish_heartbeat(
            node)

    def beat_for(self, node: str, *, started_at: float | None = None) -> None:
        """Beat on `node`'s behalf on every heartbeat tick until
        `stop_beat_for(node)`. See `LivenessEngine.beat_for`."""
        self._require_engine("_liveness_engine", "liveness").beat_for(
            node, started_at=started_at)

    def stop_beat_for(self, node: str) -> bool:
        """Stop proxy beats for `node`; True if it was being beaten for. The
        node goes silent at every receiver after 3 declared intervals."""
        return self._require_engine(
            "_liveness_engine", "liveness").stop_beat_for(node)

    # --- Introspection ---

    @property
    def message_log(self) -> list[BusMessage]:
        """Recent message log for debugging."""
        return list(self._message_log)

    def status(self) -> dict:
        """System status overview (DP-CIO-23 namespace registry)."""
        return {
            "bus_id": self.bus_id,
            "namespaces": {
                name: ns.to_dict() for name, ns in self._namespaces.items()
            },
            "modules": {
                mid: m.discovery_info() for mid, m in self._modules.items()
            },
            "bindings": [
                {"type": b["type"], "output": b.get("target") or b.get("output", "")}
                for b in self._bindings
            ],
            "transports": {
                "local": self._local.is_connected,
                "global": self._global.is_connected if self._global else None,
                "remote": self._remote.is_connected if self._remote else None,
            },
            "message_count": len(self._message_log),
        }


# --- Helper functions ---
#
# `_parse_condition_namespace` and `_compare` — the binding-expression helpers —
# moved WITH the engine to `composeio.plugins.state_manager`.
# They were used only by the bindings engine,
# which is no longer in the kernel.
