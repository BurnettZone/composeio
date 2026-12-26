"""ComposeIO Application Framework — bus-native apps in any Python program.

Extracts the internal bus pattern from ComposeUX into a reusable library.
Any Python CLI app can become a first-class ComposeIO bus client by:

1. Subclassing ComposeApp (or using ComposeApp.from_config())
2. Defining namespaces for its state
3. Connecting a transport (MQTT, UART, CAN) for external visibility

The bus dissolves the local/remote boundary — a dashboard designed in ComposeUX
on machine Y subscribes to namespaces published by a CLI app on machine X.
Same protocol, same messages, zero glue code.

Cross-platform semantics:
    This Python framework is one instantiation of the ComposeApp pattern.
    The same design (.compose.yaml) runs on:
    - Python CLI (this library) — MQTT or UART to external bus
    - CH32V003 firmware — I2C to daughterboards, CAN/UART to external bus
    - ESP32 — WiFi/MQTT + CAN bridge
    Same config, same namespace contracts, same state engines.
    Transport is an implementation detail (DP-CIO-6).

Architecture:
    ComposeApp creates two buses:
    - Internal bus: module-to-module communication within the app (never leaves process)
    - External bus: namespaces visible to ComposeIO ecosystem

    Namespaces are explicitly exported from internal → external via export().
    External → internal imports bring remote commands into the app.
    Non-exported internal namespaces are invisible to the outside world.

    On a CH32V003, the "internal bus" is the I2C register protocol to
    daughterboards and the "external bus" is CAN or UART. On a Python CLI,
    the "internal bus" is in-process and the "external bus" is MQTT. The
    crossover rules (export/import) are defined in config — not in code,
    not in firmware, not in transport-specific logic.

Transport configuration:
    The external bus accepts any Transport instance. The framework provides
    convenience methods for common setups (MQTT, UART), but the transport
    is pluggable. connect_transport() is additive — multiple transports
    can be active simultaneously (e.g., MQTT + UART).

Config-driven setup:
    app = ComposeApp.from_config("my_dashboard.compose.yaml",
                                 transport="mqtt", broker="198.51.100.17")
    app.start()

Programmatic setup:
    class MyApp(ComposeApp):
        APP_ID = "biometric-tester"

        def setup(self):
            self.register("_app/mode", engine="enum",
                          values=["idle", "setup", "running", "review"])
            self.register("test_status", engine="enum",
                          values=["idle", "running", "complete", "error"],
                          export=True)
            self.register("test_progress", engine="continuous_0_255", export=True)

        def on_ready(self):
            self.publish("test_status", "idle")

    app = MyApp()
    app.connect_transport("mqtt", broker="198.51.100.17")
    app.start()
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from composeio.app_dictionary import (
    ArgSpec, CommandSpec, DictionaryError, announce_findings, announce_payload, check_args,
    command_findings, finding, make_spec, verb_findings,
)
from composeio.bus import ComposeIOBus
from composeio.namespace import Scope
from composeio.transport import BusMessage, MessageType

logger = logging.getLogger("composeio.app")


class AppModule:
    """Base class for decomposed modules within a ComposeApp.

    Like ComposeUX's ComposerModule but with zero UI dependency.
    Modules communicate via the internal bus. Selected state is
    exported to the external bus by the app framework.

    Subclass this to decompose a complex CLI into bus-connected modules:

        class TestRunner(AppModule):
            MODULE_NAME = "test_runner"
            MODULE_MANIFEST = {
                "publishes": ["test_status", "test_progress"],
                "subscribes": ["_app/mode"],
            }

            def on_ready(self):
                self.subscribe("_app/mode", self._on_mode_change)

            def _on_mode_change(self, ns, new_val, old_val):
                if new_val == "running":
                    self._run_tests()
    """

    MODULE_NAME: str = "unnamed"
    MODULE_MANIFEST: dict[str, Any] = {
        "publishes": [],
        "subscribes": [],
    }

    def __init__(self):
        self._internal_bus: ComposeIOBus | None = None
        self._external_bus: ComposeIOBus | None = None
        self._subscriptions: list[tuple[str, Any]] = []

    def _attach(self, internal_bus: ComposeIOBus, external_bus: ComposeIOBus | None):
        """Called by ComposeApp when registering the module."""
        self._internal_bus = internal_bus
        self._external_bus = external_bus

    # --- Bus helpers ---

    def subscribe(self, namespace: str, callback: Callable):
        """Subscribe to state changes on the internal bus."""
        self._internal_bus.subscribe(namespace, callback)
        self._subscriptions.append((namespace, callback))

    def subscribe_events(self, namespace: str, callback: Callable):
        """Subscribe to events on the internal bus."""
        self._internal_bus.subscribe_events(namespace, callback)
        self._subscriptions.append((namespace, callback))

    def publish_state(self, namespace: str, value: Any):
        """Publish state to the internal bus."""
        self._internal_bus.publish_state(namespace, value, source=self.MODULE_NAME)

    def publish_event(self, namespace: str, event_type: str, data: dict | None = None):
        """Publish an event to the internal bus."""
        evt_data = dict(data) if data else {}
        evt_data.setdefault("source", self.MODULE_NAME)
        evt_data.setdefault("timestamp", time.time())
        self._internal_bus.publish_event(
            namespace, event_type, data=evt_data, source=self.MODULE_NAME
        )

    def publish_log(self, namespace: str, value: Any) -> None:
        """Publish a log entry to a log-mode namespace."""
        self._internal_bus.publish_log(namespace, value, source=self.MODULE_NAME)

    def get_state(self, namespace: str) -> Any:
        """Get current value of an internal namespace."""
        return self._internal_bus.get_state(namespace)

    # --- External bus access (for modules that explicitly bridge) ---

    def subscribe_external(self, namespace: str, callback: Callable):
        """Subscribe to state changes on the external bus.

        Use this for responding to commands from dashboards or hardware.
        Most modules should only use internal bus methods.
        """
        if self._external_bus is None:
            logger.warning(f"[{self.MODULE_NAME}] No external bus — subscribe_external ignored")
            return
        self._external_bus.subscribe(namespace, callback)

    def publish_external(self, namespace: str, value: Any):
        """Publish state directly to the external bus.

        Use this sparingly — most external publishing should go through
        the app's export mechanism, not direct module access.
        """
        if self._external_bus is None:
            logger.warning(f"[{self.MODULE_NAME}] No external bus — publish_external ignored")
            return
        self._external_bus.publish_state(namespace, value, source=self.MODULE_NAME)

    # --- Lifecycle ---

    def on_ready(self):
        """Called after app start, all modules registered, buses running.

        Override to set up subscriptions and initial state.
        """
        pass

    def on_stop(self):
        """Called before app shutdown. Override for cleanup."""
        pass

    def destroy(self):
        """Clean up subscriptions."""
        for ns, cb in self._subscriptions:
            try:
                ns_obj = self._internal_bus.get_namespace(ns)
                if ns_obj:
                    ns_obj.unsubscribe(cb)
            except (AttributeError, ValueError):
                pass
        self._subscriptions.clear()


# The source a crossover puts on every message it forwards: the loop guard (APP-C7) and, KNOWN, a
# mask over the real publisher. See [CXC-FRESH-CONNECTOR-RECEIPT].
CROSSOVER_SOURCE = "crossover"


@dataclass(frozen=True)
class _Link:
    """One crossover. `ext_ns` is the external name (the guard's key); `outbound` is true for
    internal -> external (export, route) and false for external -> internal (import)."""
    src_ns: str
    dst_ns: str
    ext_ns: str
    outbound: bool


_STATE_EVENT = frozenset({MessageType.STATE, MessageType.EVENT})


def _ignore_change(ns_name, new_val, old_val) -> None:
    """A subscriber that does nothing: its only job is to make the bus ask the transport."""


def _ignore_event(ns_name, event_type, data) -> None:
    """The event twin of `_ignore_change`."""


def _config_app_id(config: dict, config_type: str) -> str:
    """The app id a config names: `app.id` of an app-format config, else its `module`."""
    if config_type != "app":
        return config.get("module", "compose-app")
    app_block = config.get("app", {})
    return app_block.get("id", "compose-app") if isinstance(app_block, dict) else "compose-app"


def _config_access(access_block) -> tuple[list | None, list | None]:
    """(access_publish, access_subscribe) of a namespace's `access:` block; None = anyone."""
    if not isinstance(access_block, dict):
        return None, None
    publish, subscribe = access_block.get("publish"), access_block.get("subscribe")
    return (publish if isinstance(publish, list) else None,
            subscribe if isinstance(subscribe, list) else None)


class ComposeApp:
    """Base class for bus-native Python applications.

    Creates dual buses (internal + external) and manages the crossover
    between them. Use programmatically (subclass + override setup()) or
    from config (ComposeApp.from_config()).

    Dual-bus architecture:
        Internal bus — module-to-module communication, never leaves process.
            Namespaces prefixed with _app/ have an enforced default-deny
            visibility boundary: they CANNOT be exported to the external bus
            unless explicitly bridged via route_external(). This is a firewall
            model — deny all _app/ traffic to external, then whitelist via
            routing rules.
            Any non-_app/ namespace can be internal-only (just don't export it).

        External bus — connected to the ComposeIO ecosystem via transports.
            Only namespaces explicitly exported from the internal bus appear here.
            External → internal imports bring remote commands into the app.
            Transport is pluggable: MQTT, UART, CAN, or any Transport subclass.

    Crossover rules:
        export(internal_ns, external_ns=None)
            Internal state changes are forwarded to external bus.
            external_ns defaults to internal_ns (same name on both buses).
            Refuses _app/ namespaces (logs WARN, does not forward).

        route_external(internal_ns, route_as)
            Bridges an _app/ namespace to the external bus under a non-_app/
            name. This is the only way to make _app/ state visible externally.
            Logs WARN on every call — the bridge is intentional but auditable.

        import_namespace(external_ns, internal_ns=None)
            External state changes (from dashboards, hardware) are forwarded
            to the internal bus. internal_ns defaults to external_ns.

        The crossover is one-way per declaration. For bidirectional,
        call both export() and import_namespace().

    CH32V003 / firmware equivalence:
        On a CH32V003 mainboard, the same pattern applies:
        - Internal bus = I2C register protocol to daughterboards
        - External bus = CAN or UART to network
        - Modules = daughterboards (each responds to its own namespaces)
        - Crossover = mainboard bridges I2C ↔ CAN
        - Config = same .compose.yaml, compiled to binary via config.compile_binary()
        The Python ComposeApp and the C firmware runtime implement the same
        bus contract from the same config artifact.
    """

    APP_ID: str = "compose-app"
    #: The root of the app's command names ([REQ-DOOR-TELL-NAMESPACE]): its tells, `health`,
    #: `cmd/_refused` and its dictionary entry. None means the app id; a plug-in-hosted app sets
    #: `plugins/<domain>` ([CXC-SCL-BUS-NAMESPACE], Q-DOOR-HOSTED-DICT-PLACE).
    COMMAND_ROOT: str | None = None

    def __init__(self, app_id: str | None = None):
        self._app_id = app_id or self.APP_ID
        self._modules: dict[str, AppModule] = {}

        # Internal bus — always in-process, never leaves
        self._internal_bus = ComposeIOBus(bus_id=f"{self._app_id}-internal")

        # External bus — connects to ComposeIO ecosystem
        self._external_bus = ComposeIOBus(bus_id=f"{self._app_id}-external")

        # Named transports on the external bus
        self._transports: dict[str, Any] = {}

        # Crossover tables
        self._exports: dict[str, str] = {}       # internal_ns → external_ns
        self._imports: dict[str, str] = {}        # external_ns → internal_ns
        self._routes: dict[str, str] = {}         # _app/ internal_ns → external route_as name
        # (bus, on_message callback) pairs: the crossovers ride the bus's message
        # stream, not the change callback (see _wire_crossover).
        self._state_subs: list[tuple[Any, Any]] = []
        # Imported names whose transport subscription is made in THIS run (see
        # _subscribe_transports): cleared at stop(), which drops every transport.
        self._subscribed_imports: set[str] = set()
        self._import_event_noops: set[str] = set()   # for the app's life: see _subscribe_transports

        # Feedback-loop guard for bidirectional crossover (APP-C7).
        # When a crossover forwarder is actively publishing, this set
        # contains the namespace being forwarded, preventing re-entrant
        # forwarding in the reverse direction. Shared by every thread, so it
        # is taken and released under a lock (_crossover_enter / _crossover_leave).
        self._crossover_active: set[str] = set()
        self._crossover_lock = threading.Lock()

        # Config source (if loaded from file)
        self._config: dict | None = None
        self._config_path: str | None = None

        # Lifecycle state
        self._started = False
        self._setup_done = False

        # The command dictionary ([SPEC:CXC-AGENT-DOOR]): opt-in, empty unless command() is called.
        self._commands: dict[str, CommandSpec] = {}
        self._setup_commands: set[str] = set()    # declared while setup() ran: it declares them again
        self._in_setup = False
        self._tell_index: dict[str, CommandSpec] = {}
        self._subscribed_tells: set[str] = set()
        self._tell_listening = False
        self._dict_open = False                     # past start()'s announce point, until stop()
        self._dict_revision = 0
        self._dict_warnings: list[dict] = []
        self._refusals: dict[str, int] = {}
        self._stopping = False

    @classmethod
    def from_config(
        cls,
        config_path: str,
        app_id: str | None = None,
        **transport_kwargs,
    ) -> ComposeApp:
        """Create a ComposeApp from a ComposeIO YAML config file.

        The config defines namespaces, state engines, and bindings.
        All namespaces from the config are registered on the internal bus
        and exported to the external bus (the config describes what's
        visible to the ecosystem).

        Args:
            config_path: Path to .compose.yaml or ComposeIO module YAML
            app_id: Override app ID (defaults to config's app.id or module field)
            **transport_kwargs: Passed to connect_transport() after setup.
                Example: from_config("dash.yaml", transport="mqtt", broker="198.51.100.10")

        Returns:
            A configured ComposeApp instance (not yet started).
        """
        from composeio.config import load_config, apply_config, _detect_config_type

        config = load_config(config_path)
        app = cls(app_id=app_id or _config_app_id(config, _detect_config_type(config)))
        app._config = config
        app._config_path = config_path

        # Apply config to internal bus (registers namespaces, bindings)
        apply_config(app._internal_bus, config)

        # Determine config format: app-style (has namespace dicts with export/import)
        # vs traditional module config (has 'role' key → export all non-_ namespaces)
        if "role" in config:
            # Legacy behavior: export all non-_ namespaces
            for ns_name in app._internal_bus.namespaces:
                if not ns_name.startswith("_"):  # Don't export infrastructure
                    app.export(ns_name)
        else:
            app._apply_app_format(config)

        # Connect transport if specified via kwargs (legacy single-transport shortcut)
        transport_type = transport_kwargs.pop("transport", None)
        if transport_type:
            app.connect_transport(transport_type, **transport_kwargs)

        return app

    def _apply_app_format(self, config: dict) -> None:
        """An app-format config: per-namespace export/import/route_external and the bus
        protocol extension fields, then the `commands:` of the app block
        ([REQ-DOOR-DICT-YAML]), then its transports (P1-3)."""
        for ns_def in config.get("namespaces", []):
            if isinstance(ns_def, dict):
                self._apply_namespace_def(ns_def)
        app_block = config.get("app", {})
        if isinstance(app_block, dict):
            for entry in app_block.get("commands") or []:
                self._declare_from_entry(entry)
            for transport_entry in app_block.get("transports", []):
                if isinstance(transport_entry, dict) and transport_entry.get("type"):
                    t_kwargs = {k: v for k, v in transport_entry.items() if k != "type"}
                    self.connect_transport(transport_entry["type"], **t_kwargs)

    def _apply_namespace_def(self, ns_def: dict) -> None:
        """One namespace of an app-format config (BP-EXT-LOG, BP-EXT-ACCESS, the crossovers)."""
        from composeio.config import ConfigError

        name = ns_def.get("name", "")
        ns_mode = ns_def.get("mode", "state")
        ns_retention = ns_def.get("retention", 100)
        ns_access_publish, ns_access_subscribe = _config_access(ns_def.get("access", {}))

        # Re-register on internal bus with extension fields
        # (apply_config already registered the namespace with engine;
        #  update mode/retention/access on the existing namespace)
        int_ns_obj = self._internal_bus.get_namespace(name)
        if int_ns_obj:
            int_ns_obj.mode = ns_mode
            int_ns_obj.retention = ns_retention
            int_ns_obj.access_publish = ns_access_publish
            int_ns_obj.access_subscribe = ns_access_subscribe
            if ns_mode == "log":
                import collections
                int_ns_obj._log_entries = collections.deque(maxlen=ns_retention)

        if ns_def.get("export"):
            self.export(name, ns_def.get("export_as"))
        if ns_def.get("import"):
            import_from = ns_def.get("import_from")
            self.import_namespace(import_from or name, name if import_from else None)
        if name.startswith("_app/") and ns_def.get("route_external"):
            route_as = ns_def.get("route_as")
            if not route_as:
                raise ConfigError(
                    f"route_as is required when routing an _app/ namespace "
                    f"to external bus: '{name}'"
                )
            self.route_external(name, route_as)

    # --- Namespace registration ---

    def register(
        self,
        namespace: str,
        engine: str | dict = "binary",
        export: bool = False,
        external_name: str | None = None,
        label: str | None = None,
        mode: str = "state",
        retention: int = 100,
        access_publish: list[str] | None = None,
        access_subscribe: list[str] | None = None,
        **engine_kwargs,
    ) -> None:
        """Register a namespace on the internal bus.

        Args:
            namespace: Namespace identifier (e.g., "test_status", "_app/mode")
            engine: State engine config — string ("binary", "tri_level",
                    "continuous_0_255") or dict ({"type": "enum", "values": [...]})
            export: If True, automatically export to external bus
            external_name: Name on external bus (defaults to namespace)
            label: Human-readable display label
            mode: Namespace mode — "state", "event_only", or "log" (BP-EXT-LOG)
            retention: Max log entries retained (log mode only). Default: 100.
            access_publish: Publisher whitelist (None = any source allowed)
            access_subscribe: Subscriber whitelist (None = any client allowed)
            **engine_kwargs: If engine is a string type, these are passed
                            to construct a dict config. Example:
                            register("x", engine="enum", values=["a","b"])
        """
        # Enforce _app/ default-deny boundary
        if namespace.startswith("_app/") and export:
            raise ValueError(
                "_app/ namespaces cannot be exported directly. "
                "Use route_external() to bridge explicitly."
            )

        # Build engine config from kwargs if needed
        if isinstance(engine, str) and engine_kwargs:
            engine_config = {"type": engine, **engine_kwargs}
        else:
            engine_config = engine

        self._internal_bus.register_namespace(
            namespace, engine_config, label=label,
            mode=mode, retention=retention,
            access_publish=access_publish, access_subscribe=access_subscribe,
        )

        if export:
            self.export(namespace, external_name)

    def export(self, internal_ns: str, external_ns: str | None = None) -> None:
        """Export an internal namespace to the external bus.

        When the internal namespace's state changes, the new value is
        forwarded to the external bus under external_ns (defaults to
        same name). This makes the namespace visible to ComposeUX
        dashboards, other bus clients, and hardware via MQTT.

        Refuses _app/ namespaces — use route_external() instead.
        """
        # Enforce _app/ default-deny boundary at runtime
        if internal_ns.startswith("_app/"):
            logger.warning(
                f"Refusing to export _app/ namespace '{internal_ns}' "
                f"— use route_external() to bridge explicitly"
            )
            return

        external_ns = external_ns or internal_ns
        self._exports[internal_ns] = external_ns

        # Register on external bus with same engine config, mode, and access policy
        int_ns = self._internal_bus.get_namespace(internal_ns)
        if int_ns:
            self._external_bus.register_namespace(
                external_ns,
                int_ns.state_engine.to_dict(),
                label=int_ns.label,
                mode=int_ns.mode,
                retention=int_ns.retention,
                access_publish=int_ns.access_publish,
                access_subscribe=int_ns.access_subscribe,
            )

    def import_namespace(self, external_ns: str, internal_ns: str | None = None) -> None:
        """Import an external namespace into the internal bus.

        When the external namespace's state changes (e.g., a dashboard
        button press via MQTT), the new value is forwarded to the
        internal bus under internal_ns (defaults to same name).
        """
        internal_ns = internal_ns or external_ns
        self._imports[external_ns] = internal_ns

        # Ensure internal namespace exists
        self._internal_bus.ensure_namespace(internal_ns)

        # Pre-register external namespace with same engine config as internal
        # (mirrors the pattern in export()). Without this, the external bus
        # namespace is lazily created with default 'binary' engine on first
        # message arrival, which may lose type information.
        int_ns_obj = self._internal_bus.get_namespace(internal_ns)
        if int_ns_obj:
            self._external_bus.register_namespace(
                external_ns,
                int_ns_obj.state_engine.to_dict(),
                label=int_ns_obj.label,
                mode=int_ns_obj.mode,
                retention=int_ns_obj.retention,
                access_publish=int_ns_obj.access_publish,
                access_subscribe=int_ns_obj.access_subscribe,
            )

    def route_external(self, internal_ns: str, route_as: str) -> None:
        """Bridge an _app/ namespace to the external bus under a different name.

        This is the only way to make _app/ namespaces visible externally.
        The _app/ prefix enforces a default-deny visibility boundary;
        route_external() is the explicit whitelist mechanism.

        Args:
            internal_ns: Must start with '_app/'. The private namespace to bridge.
            route_as: REQUIRED. The name on the external bus. Must NOT start
                      with '_app/' (the private prefix must not leak).

        Raises:
            ValueError: If internal_ns does not start with '_app/' (use export()),
                        or if route_as starts with '_app/'.
        """
        if not internal_ns.startswith("_app/"):
            raise ValueError(
                "route_external() is only for _app/ namespaces. "
                "Use export() instead."
            )
        if route_as.startswith("_app/"):
            raise ValueError(
                "route_as must not start with _app/ — "
                "the external name must be outside the private boundary."
            )

        logger.warning(
            f"_app/ namespace '{internal_ns}' bridged to external bus "
            f"as '{route_as}' — verify this is intentional"
        )

        # Register the external namespace with the same engine config, mode, and access
        int_ns = self._internal_bus.get_namespace(internal_ns)
        if int_ns:
            self._external_bus.register_namespace(
                route_as,
                int_ns.state_engine.to_dict(),
                label=int_ns.label,
                mode=int_ns.mode,
                retention=int_ns.retention,
                access_publish=int_ns.access_publish,
                access_subscribe=int_ns.access_subscribe,
            )

        self._routes[internal_ns] = route_as

    # --- Module management ---

    def add_module(self, module: AppModule) -> None:
        """Register a module with the app."""
        self._modules[module.MODULE_NAME] = module
        module._attach(self._internal_bus, self._external_bus)

    # --- Publishing (convenience for apps without modules) ---

    def publish(self, namespace: str, value: Any, source: str = "") -> None:
        """Publish state to the internal bus.

        If the namespace is exported, the value is automatically
        forwarded to the external bus.
        """
        src = source or self._app_id
        self._internal_bus.publish_state(namespace, value, source=src)

    def publish_event(self, namespace: str, event_type: str, data: dict | None = None) -> None:
        """Publish an event to the internal bus."""
        self._internal_bus.publish_event(
            namespace, event_type, data=data, source=self._app_id
        )

    def publish_log(self, namespace: str, value: Any, source: str = "") -> None:
        """Publish a log entry to a log-mode namespace on the internal bus."""
        src = source or self._app_id
        self._internal_bus.publish_log(namespace, value, source=src)

    def get_state(self, namespace: str) -> Any:
        """Get current value of an internal namespace."""
        return self._internal_bus.get_state(namespace)

    def subscribe(self, namespace: str, callback: Callable) -> None:
        """Subscribe to state changes on the internal bus."""
        self._internal_bus.subscribe(namespace, callback)

    # --- The command dictionary ([SPEC:CXC-AGENT-DOOR], build step 1) ---
    #
    # OPT-IN ([REQ-DOOR-DICT-PRESENCE]): an app that never calls command() announces nothing,
    # publishes and subscribes to nothing new, and starts exactly as before. ONE declaration
    # derives the announced entry, both views and the args' check (composeio.app_dictionary).

    def command(self, name: str, args: Sequence[ArgSpec] = (), kind: str = "tell", *,
                human: str, agent: str, **options) -> CommandSpec:
        """Declare one command, checked at once ([REQ-DOOR-DICT-DECLARATION]).

        `kind` answers ONE question, "does the caller need an outcome": `tell` is a plain
        message on `<root>/cmd/<name>` (or `namespace=`), fire and forget, never retained;
        `ask` is a layer 1 verb, `<app_id>_<name>` (or `verb=`). Until layer 1 is built (build
        step 2) an ask is announced and the conformance check reports `ask-without-host`.
        `human` and `agent` are the two views; the agent LINE is derived from the typed args.
        Options: `agent_callable` (default True: an agent is a caller like any other, CXC-CREDO),
        `namespace` (a tell's topic), `verb` (an ask's verb). Raises DictionaryError with the
        rule's code, or TypeError for an unknown option; nothing is declared then.
        Called in setup(), which runs again at every start(). The dictionary is fixed from
        start() to stop(): a call after start() raises DictionaryError `after-start`."""
        self._refuse_after_start(name)
        spec = make_spec((self._command_root(), self._app_id), name, args, kind,
                         {"human": human, "agent": agent, **options})
        found = command_findings(spec, self._commands) or self._admission_findings(spec)
        if found:
            raise DictionaryError(found[0]["code"], found[0]["command"], found[0]["text"])
        self._commands[spec.name] = spec
        if self._in_setup:
            self._setup_commands.add(spec.name)
        self._index_tells()
        if spec.kind == "tell":
            # BEFORE any subscription ([CXC-SCL-COMMAND-NAMESPACE-DECLARED]).
            self._external_bus.declare_command(spec.topic)
        return spec

    def remove_command(self, name: str) -> None:
        """Withdraw one command before start(); after start() it raises `after-start`."""
        self._refuse_after_start(name)
        if name not in self._commands:
            raise DictionaryError("unknown-command", str(name), "no command of that name is declared")
        del self._commands[name]
        self._setup_commands.discard(name)
        self._index_tells()

    def _refuse_after_start(self, name) -> None:
        """Loud, never silent: a change of the dictionary while the app runs is refused, so no
        command is announced in one run and lost at the next start()."""
        if self._dict_open:
            logger.error(f"dictionary refused: after-start {name!r} (app '{self._app_id}')")
            raise DictionaryError("after-start", str(name),
                                  "the dictionary is fixed from start() to stop(): declare commands in setup()")

    def on_command(self, name: str, args: dict, caller: str) -> None:
        """The handler of every `tell` ([REQ-DOOR-DICT-HANDLERS]): `args` checked, defaults
        filled; `caller` the sender's stamp as received. An app with a tell overrides this."""
        raise NotImplementedError(f"{type(self).__name__} declares tell {name!r} and has no on_command")

    def answer(self, name: str, args: dict, caller: str) -> dict:
        """The handler of every `ask`, returning a JSON object (layer 1's answer, build step 2).
        An app with an ask overrides this."""
        raise NotImplementedError(f"{type(self).__name__} declares ask {name!r} and has no answer")

    def health(self) -> dict:
        """The app's own health, a JSON object published as state at `<root>/health`.
        Not `status()`, which stays the framework's diagnostics (Q-DOOR-STATUS-NAME)."""
        return {"ok": True}

    def publish_health(self) -> None:
        """Publish `health()` as retained state at `<root>/health` on the external bus."""
        self._external_bus.publish_state(f"{self._command_root()}/health", self.health(),
                                         source=self._app_id)

    def dictionary(self) -> dict:
        """The announced payload, at the current revision ([SCHEMA-DOOR-DICTIONARY-ANNOUNCE])."""
        return self._dict_payload()

    def _command_root(self) -> str:
        return self.COMMAND_ROOT or self._app_id

    def _dict_topic(self) -> str:
        if self.COMMAND_ROOT:
            return f"{self.COMMAND_ROOT}/_dict/{self._app_id}"
        return f"_dict/{self._app_id}"

    def _dict_payload(self, gone: bool = False) -> dict:
        return announce_payload(self._app_id, self._external_bus.bus_id, self._dict_revision,
                                list(self._commands.values()), gone=gone)

    def _layer1_owner(self):
        """THE STEP-2 SEAM (CMP-DOOR-APP-ASK-ADAPTER): the layer 1 owner that would carry this
        app's asks. None in build step 1, so every ask is `ask-without-host`."""
        return None

    def _has_handler(self, kind: str) -> bool:
        method = "on_command" if kind == "tell" else "answer"
        return getattr(type(self), method) is not getattr(ComposeApp, method)

    def _admission_findings(self, spec: CommandSpec) -> list[dict]:
        """What command() refuses beyond the declaration's own rules: an announce over D-11."""
        payload = announce_payload(self._app_id, self._external_bus.bus_id, self._dict_revision,
                                   [*self._commands.values(), spec])
        return announce_findings(payload)

    def _dictionary_findings(self) -> list[dict]:
        """Every finding of the dictionary as it stands: the declaration rules again (a cap may
        have changed), a handler per command, the asks' verbs and host, the topics declared
        commands, the announce size. start() and composeio.app_conformance both call this."""
        specs, out, taken = list(self._commands.values()), [], set()
        for spec in specs:
            out += command_findings(spec, taken)
            taken.add(spec.name)
            if not self._has_handler(spec.kind):
                out.append(finding("no-handler", spec.name, f"a {spec.kind} needs its handler"))
            out += self._binding_findings(spec)
        out += verb_findings(specs, self._app_id)
        if specs:
            out += announce_findings(self._dict_payload())
        return out

    def _binding_findings(self, spec: CommandSpec) -> list[dict]:
        if spec.kind == "ask":
            if self._layer1_owner() is None:
                return [finding("ask-without-host", spec.name,
                                "no layer 1 owner serves this ask; a caller reads the app's state")]
            return []
        ns = self._external_bus.get_namespace(spec.topic)
        if ns is None or not ns.command:
            return [finding("bad-topic", spec.name, f"{spec.topic!r} is not declared a command")]
        return []

    def _dictionary_preflight(self) -> None:
        """start()'s check, before any bus starts: a command with no handler REFUSES the start
        (the one refusal); every other finding is a WARNING and an entry of status()."""
        found = self._dictionary_findings()
        missing = tuple(f["command"] for f in found if f["code"] == "no-handler")
        if missing:
            logger.error(f"dictionary refused: no-handler {list(missing)} (app '{self._app_id}')")
            raise DictionaryError("no-handler", missing[0],
                                  f"no handler for {list(missing)}: override on_command / answer",
                                  missing)
        self._dict_warnings = found
        if found:
            codes = ", ".join(f"{f['code']} {f['command']}" for f in found)
            logger.warning(f"dictionary warning: {codes} (app '{self._app_id}'): "
                           + "; ".join(f["text"] for f in found))

    def _index_tells(self) -> None:
        self._tell_index = {s.topic: s for s in self._commands.values() if s.kind == "tell"}

    def _open_dictionary(self) -> None:
        """At EVERY start(), after the crossovers and discovery: receive every tell with both
        hooks, then announce, then publish the health. Nothing at all for an app with no command."""
        self._dict_open = True
        if not self._commands and self._dict_revision == 0:
            return
        if not self._tell_listening:   # listening BEFORE subscribing: nothing arrives unheard
            self._tell_listening = True
            self._external_bus.on_message(self._on_tell)
        for spec in self._tell_index.values():
            if spec.topic not in self._subscribed_tells:
                self._subscribed_tells.add(spec.topic)
                self._external_bus.subscribe_pattern(spec.topic, _ignore_change)
        self._announce()
        self.publish_health()

    def _announce(self, gone: bool = False, changed: bool = True) -> None:
        """Publish `_dict/<app_id>` as retained state: the revision is raised on a change and
        kept on a re-announce (a transport attached after start)."""
        self._dict_revision += 1 if changed else 0
        self._external_bus.publish_state(self._dict_topic(), self._dict_payload(gone=gone),
                                         source=self._app_id)

    def _reannounce_dictionary(self) -> None:
        if self._dict_open and self._dict_revision:
            self._announce(changed=False)

    def _withdraw_dictionary(self) -> None:
        """At stop(): the `gone` entry at the next revision, then no more tells. Only the
        commands setup() declared go, since setup() declares them again at the next start();
        one declared before start() outside setup() (or by from_config) is kept."""
        if self._dict_revision:
            self._announce(gone=True)
        if self._tell_listening:
            self._tell_listening = False
            self._external_bus.off_message(self._on_tell)
        for topic in self._subscribed_tells:    # the next start() subscribes on ITS transports
            with contextlib.suppress(AttributeError, ValueError):
                self._external_bus.get_namespace(topic).unsubscribe(_ignore_change)
        self._subscribed_tells.clear()
        self._dict_open = False
        self._commands = {n: s for n, s in self._commands.items() if n not in self._setup_commands}
        self._setup_commands.clear()
        self._index_tells()

    def _on_tell(self, msg) -> None:
        """One message of the external bus: a tell is checked, then handled or refused. A
        retained copy is never acted on (the kernel has dropped and counted it already)."""
        spec = self._tell_index.get(msg.namespace)
        if spec is None or msg.type is not MessageType.STATE or msg.retained:
            return
        args, reason, detail = self._screen_tell(spec, msg.value, msg.source)
        if reason:
            self._refuse(spec.name, msg.source, reason, detail)
            return
        try:
            self.on_command(spec.name, args, msg.source)
        except Exception:
            logger.exception(f"on_command {spec.name!r} of app '{self._app_id}' raised")

    def _screen_tell(self, spec: CommandSpec, value, caller: str):
        """(args, "", "") for a tell to hand over, or (None, reason, detail) to refuse it."""
        if self._stopping:
            return None, "app-stopping", "the app is stopping"
        if not spec.agent_callable and caller.startswith(("agent-", "harness:agent-")):
            return None, "not-agent-callable", f"{spec.name!r} does not accept an agent caller"
        args, why = check_args(spec, value)
        return (args, "", "") if args is not None else (None, "bad-args", why)

    def _refuse(self, command: str, caller: str, reason: str, detail: str) -> None:
        self._refusals[reason] = self._refusals.get(reason, 0) + 1
        self._external_bus.publish_event(
            f"{self._command_root()}/cmd/_refused", "refused",
            data={"command": command, "caller": caller, "reason": reason, "detail": detail},
            source=self._app_id)

    def _declare_from_entry(self, entry) -> CommandSpec:
        """One entry of a `.compose.yaml` `commands:` list as the same command() call
        ([CFG-DOOR-COMPOSE-YAML-COMMANDS]): every field is command()'s, checked the same way."""
        if not isinstance(entry, dict):
            raise DictionaryError("bad-command", str(entry), "a commands: entry is a mapping")
        fields = dict(entry)
        name = fields.pop("name", None)
        try:
            args = [ArgSpec(**a) for a in (fields.pop("args", None) or [])]
        except TypeError as exc:
            raise DictionaryError("bad-arg", str(name), f"an args: entry: {exc}") from exc
        try:
            spec = self.command(name, args, fields.pop("kind", "tell"),
                                human=fields.pop("human", ""), agent=fields.pop("agent", ""),
                                **fields)
        except TypeError as exc:
            raise DictionaryError("bad-command", str(name), f"{exc}") from exc
        return spec

    def _dictionary_status(self) -> dict:
        return {"commands": list(self._commands), "revision": self._dict_revision,
                "warnings": list(self._dict_warnings), "refused": dict(self._refusals)}

    # --- Transport management ---

    def connect_transport(self, transport_type: str, **kwargs) -> None:
        """Connect a transport to the external bus.

        Transports are additive — connecting MQTT doesn't replace UART.
        Multiple transports can be active simultaneously.

        Args:
            transport_type: One of "mqtt", "uart", or a Transport instance key.
            **kwargs: Transport-specific configuration.

        MQTT kwargs: broker (str), port (int, default 1883), client_id (str)
        UART kwargs: port (str, e.g. "/dev/ttyUSB0"), baudrate (int, default 115200)

        Examples:
            app.connect_transport("mqtt", broker="198.51.100.17")
            app.connect_transport("uart", port="/dev/ttyUSB0", baudrate=115200)
        """
        if transport_type == "mqtt":
            transport = self._create_mqtt_transport(**kwargs)
        elif transport_type == "uart":
            transport = self._create_uart_transport(**kwargs)
        elif transport_type == "http_relay":
            transport = self._create_http_relay_transport(**kwargs)
        else:
            raise ValueError(f"Unknown transport type: {transport_type}. Use 'mqtt', 'uart', or 'http_relay'.")

        if transport is None:
            return  # Creation failed (logged already)

        self._add_transport(transport_type, transport)

    def connect_transport_instance(self, name: str, transport: Any) -> None:
        """Connect a pre-configured Transport instance to the external bus.

        Use this for custom transports or when you need fine-grained control.
        The transport must implement the composeio.transport.Transport interface.
        """
        self._add_transport(name, transport)

    def disconnect_transport(self, name: str) -> None:
        """Disconnect a named transport from the external bus."""
        if name not in self._transports:
            return
        transport = self._transports.pop(name)
        transport.stop()
        # Clear from bus transport slots
        if self._external_bus._global is transport:
            self._external_bus._global = None
        if self._external_bus._remote is transport:
            self._external_bus._remote = None
        logger.info(f"Transport '{name}' disconnected")

    def _add_transport(self, name: str, transport: Any) -> None:
        """Add a transport to the external bus."""
        if name in self._transports:
            self.disconnect_transport(name)

        # Assign to first available slot (global, then remote)
        if self._external_bus._global is None:
            self._external_bus._global = transport
        elif self._external_bus._remote is None:
            self._external_bus._remote = transport
        else:
            logger.warning(
                f"Both transport slots full. Replacing global with '{name}'. "
                f"Consider using a transport multiplexer for 3+ transports."
            )
            self._external_bus._global = transport

        self._transports[name] = transport
        if self._started:
            # The incoming dispatch (arrival stamp included) was wired by the
            # kernel itself when the slot assignment above attached the
            # transport to the started external bus (composebus 0.1.6,
            # [REQ-BUS-ARRIVAL-STAMP]), so the app no longer wires it here.
            # Re-subscribe the transport to all namespaces that have bus-level
            # subscribers (imports, exports). Without this, MQTT won't receive
            # messages for namespaces that were wired before the transport existed.
            for ns_name in self._external_bus.namespaces:
                transport.subscribe(ns_name, lambda msg: None)
            # Pattern subscriptions made before this transport existed widen
            # it too ([CXC-FL-PATTERN]).
            sub_pat = getattr(transport, "subscribe_pattern", None)
            if sub_pat is not None:
                for pattern, _cb in self._external_bus._pattern_subs:
                    sub_pat(pattern)
            transport.start()
            # The retained dictionary again, at the same revision, for the new link.
            self._reannounce_dictionary()
        logger.info(f"Transport '{name}' connected to external bus")

    def _create_mqtt_transport(self, **kwargs) -> Any:
        try:
            from composeio.transport_mqtt import MQTTTransport
        except ImportError:
            logger.error("paho-mqtt not installed. Run: pip install paho-mqtt")
            return None
        return MQTTTransport(
            broker=kwargs.get("broker", "localhost"),
            port=kwargs.get("port", 1883),
            client_id=kwargs.get("client_id", self._app_id),
        )

    def _create_uart_transport(self, **kwargs) -> Any:
        try:
            from composeio.transport_uart import UARTTransport
        except ImportError:
            logger.error("pyserial not installed. Run: pip install pyserial")
            return None
        return UARTTransport(
            port=kwargs.get("port", "/dev/ttyUSB0"),
            baudrate=kwargs.get("baudrate", 115200),
        )

    def _create_http_relay_transport(self, **kwargs) -> Any:
        try:
            from composeio.transport_http_relay import HttpRelayTransport
        except ImportError:
            logger.error("composeio.transport_http_relay not available")
            return None
        return HttpRelayTransport(
            endpoint=kwargs.get("endpoint", "http://localhost:8422/messages"),
            channel=kwargs.get("channel", self._app_id),
            direction=kwargs.get("direction", "outbound"),
            filter_namespaces=kwargs.get("filter"),
            batch_interval_ms=kwargs.get("batch_interval_ms", 0),
        )

    # --- Bus access (for advanced use) ---

    @property
    def internal_bus(self) -> ComposeIOBus:
        """Direct access to the internal bus. Use for advanced patterns."""
        return self._internal_bus

    @property
    def external_bus(self) -> ComposeIOBus:
        """Direct access to the external bus. Use sparingly."""
        return self._external_bus

    # --- Lifecycle ---

    def setup(self):
        """Override to define namespaces, modules, and exports.

        Called before buses start. Use self.register(), self.export(),
        self.import_namespace(), and self.add_module() here.

        Not called when using from_config() — config drives setup instead.
        """
        pass

    def _run_setup(self) -> None:
        """setup(), with the commands it declares marked as setup()'s ([REQ-DOOR-DICT-DECLARATION])."""
        self._in_setup = True
        try:
            self.setup()
        finally:
            self._in_setup = False

    def on_ready(self):
        """Override for post-start initialization.

        Called after buses are running, transports are connected,
        and all crossover bridges are active.
        """
        pass

    def on_stop(self):
        """Override for pre-shutdown cleanup."""
        pass

    def start(self) -> None:
        """Start the app: setup, start buses, connect transports, wire crossovers."""
        if self._started:
            return

        # 1. Let subclass define namespaces and modules (skip if from_config). Once: the
        #    conformance check may have run it already ([REQ-DOOR-DICT-CONFORMANCE]).
        if self._config is None and not self._setup_done:
            self._run_setup()
        self._setup_done = True

        # 1b. A declared command with no handler refuses the start, before any bus starts
        #     ([REQ-DOOR-DICT-HANDLERS]); nothing at all for an app with no command.
        self._dictionary_preflight()

        # 2. Start buses.
        #
        # ⛔ ONLY THE EXTERNAL BUS ANNOUNCES A CLOCK. A ComposeApp holds TWO
        # buses, and both used to call `start()` with the default
        # `announce_time=True` — which was two one-shot ticks and looked
        # harmless. Now that `_bus/time` is a REAL 1 Hz signal,
        # that same line would run TWO
        # clocks and TWO heartbeats in one process, forever.
        #
        # The internal bus is the app's PRIVATE in-process fabric — the same
        # "leaf, not master" case `source_bus.py` already passes
        # `announce_time=False` for, and for the identical reason: a clock is a
        # bus MASTER's announcement, and two masters in one process is a clock
        # argument, not a feature. The app's liveness and time belong to the bus
        # it actually shares with the fleet.
        self._internal_bus.start(announce_time=False)
        self._external_bus.start()

        # 3. Start any pre-connected transports
        for name, transport in self._transports.items():
            if not transport.is_connected:
                transport.start()

        # 4. Wire crossover bridges
        self._wire_exports()
        self._wire_imports()

        # 4b. Publish discovery on external bus (APP-C6)
        self._publish_discovery()

        # 4c. The command dictionary: tells received, `_dict/<app_id>` and `<root>/health`
        #     announced (announce-then-bind, [REQ-DOOR-DICT-ANNOUNCE]). No-op with no command.
        self._open_dictionary()

        # 5. Notify modules
        for module in self._modules.values():
            module.on_ready()

        # 6. App-level ready
        self.on_ready()

        self._started = True

        transport_names = list(self._transports.keys())
        routes_info = f", {len(self._routes)} routes" if self._routes else ""
        logger.info(
            f"App '{self._app_id}' started — "
            f"{len(self._internal_bus.namespaces)} internal namespaces, "
            f"{len(self._exports)} exports, "
            f"{len(self._imports)} imports"
            f"{routes_info}"
            f"{', transports: ' + ', '.join(transport_names) if transport_names else ''}"
        )

    def stop(self) -> None:
        """Stop the app: notify modules, disconnect transports, stop buses."""
        if not self._started:
            return

        self._stopping = True       # a tell from now on is refused `app-stopping`
        self.on_stop()

        for module in self._modules.values():
            module.on_stop()
            module.destroy()

        self._withdraw_dictionary()  # the `gone` entry, while the transports are still up
        self._teardown_crossovers()

        for name in list(self._transports):
            self.disconnect_transport(name)

        self._external_bus.stop()
        self._internal_bus.stop()

        self._started = False
        self._stopping = False
        self._setup_done = False     # setup() runs again at the next start(), as it always has
        logger.info(f"App '{self._app_id}' stopped")

    def run_forever(self) -> None:
        """Start and block until KeyboardInterrupt. Convenience for CLI apps."""
        self.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    # --- Status / introspection ---

    def status(self) -> dict:
        """App status for diagnostics.

        Routes (_app/ bridges) are shown separately from exports with
        a BRIDGED marker to distinguish intentional _app/ exceptions.
        """
        # Build namespace mode summary for richer diagnostics
        namespace_modes = {}
        for ns_name, ns_obj in self._internal_bus.namespaces.items():
            info = {"mode": ns_obj.mode}
            if ns_obj.mode == "log":
                info["retention"] = ns_obj.retention
                info["log_entries"] = len(ns_obj._log_entries)
            if ns_obj.access_publish:
                info["access_publish"] = ns_obj.access_publish
            if ns_obj.access_subscribe:
                info["access_subscribe"] = ns_obj.access_subscribe
            namespace_modes[ns_name] = info

        return {
            "app_id": self._app_id,
            "started": self._started,
            "config_path": self._config_path,
            "internal_bus": self._internal_bus.status(),
            "external_bus": self._external_bus.status(),
            "namespace_modes": namespace_modes,
            "modules": list(self._modules.keys()),
            "exports": dict(self._exports),
            "imports": dict(self._imports),
            "routes": {
                k: f"BRIDGED -> {v}" for k, v in self._routes.items()
            },
            "transports": {
                name: {"connected": t.is_connected}
                for name, t in self._transports.items()
            },
            "dictionary": self._dictionary_status(),
        }

    # --- Internal: crossover wiring ---

    def _crossover_enter(self, key: str) -> bool:
        """Take the re-entrancy guard for `key`; False when someone already holds it.

        Check and add are ONE step under the lock: the set is shared by every thread, and a
        bare `if key in set: ... set.add(key)` lets two threads both pass the check."""
        with self._crossover_lock:
            if key in self._crossover_active:
                return False
            self._crossover_active.add(key)
            return True

    def _crossover_leave(self, key: str) -> None:
        with self._crossover_lock:
            self._crossover_active.discard(key)

    @staticmethod
    def _publish_forwarded(dst_bus, dst_ns: str, msg) -> None:
        """Publish `msg` on `dst_bus` as the crossover's own: value, event type and data
        verbatim, source "crossover" (the loop guard)."""
        if msg.type is MessageType.STATE:
            dst_bus.publish_state(dst_ns, msg.value, source=CROSSOVER_SOURCE)
        elif msg.type is MessageType.EVENT:
            dst_bus.publish_event(dst_ns, msg.event_type, data=msg.data,
                                  source=CROSSOVER_SOURCE)
        else:
            dst_bus.publish_log(dst_ns, msg.value, source=CROSSOVER_SOURCE)

    def _wire_crossover(self, src_bus, dst_bus, link: _Link, kinds: frozenset) -> None:
        """Forward every message of `link.src_ns` on `src_bus` to `link.dst_ns` on `dst_bus`.

        ONE implementation for export, route and import (it was three copies, and one of
        them for events and one for log entries).

        RECEIPT, NOT CHANGE ([CXC-FRESH-RECEIPT], [APP-ARCH-CROSSOVER]).
        `Namespace.subscribe` callbacks fire only when the value CHANGED, so a
        crossover that rode them forwarded a steady signal once and then went
        silent: the far receiver, which counts age from the last receipt,
        condemned a healthy publisher as stale. A repeat IS the publisher's
        liveness. The bus's message stream sees every publish and every accepted
        inbound message, so the connector rides that and forwards each one: it
        never decides that a repeat is not worth forwarding.

        LOOP GUARD (APP-C7), as it has always been: the forwarded message carries
        source "crossover", and an EXPORT never forwards a message whose source is
        "crossover" (it came in through an import: the reverse direction). Within
        one name, a forward in flight (`_crossover_active`) stands the reverse
        forwarder down. No record of what was seen, no sequence number read.
        """
        def _forward(msg) -> None:
            if msg.namespace != link.src_ns or msg.type not in kinds:
                return
            if link.outbound and msg.source == CROSSOVER_SOURCE:
                return
            if not self._crossover_enter(link.ext_ns):
                return
            try:
                self._publish_forwarded(dst_bus, link.dst_ns, msg)
            finally:
                self._crossover_leave(link.ext_ns)

        src_bus.on_message(_forward)
        self._state_subs.append((src_bus, _forward))

    def _wire_exports(self):
        """Forward internal bus namespaces to the external bus.

        Every state publish (change or repeat, APP-C2), event, and log entry of a
        log-mode namespace is forwarded with source 'crossover' (APP-C7).
        """
        for internal_ns, external_ns in self._exports.items():
            kinds = _STATE_EVENT
            ns_obj = self._internal_bus.get_namespace(internal_ns)
            if ns_obj and ns_obj.mode == "log":      # BP-EXT-LOG
                kinds = kinds | {MessageType.LOG_ENTRY}
            self._wire_crossover(self._internal_bus, self._external_bus,
                                 _Link(internal_ns, external_ns, external_ns, True), kinds)
        # _app/ routes: same forwarding, state and events
        for internal_ns, route_as in self._routes.items():
            self._wire_crossover(self._internal_bus, self._external_bus,
                                 _Link(internal_ns, route_as, route_as, True), _STATE_EVENT)

    def _wire_imports(self):
        """Forward external bus namespaces to the internal bus: every state publish
        (change or repeat, APP-C3) and event, with source 'crossover' (APP-C7)."""
        for external_ns, internal_ns in self._imports.items():
            self._subscribe_transports(external_ns)
            self._wire_crossover(self._external_bus, self._internal_bus,
                                 _Link(external_ns, internal_ns, external_ns, False),
                                 _STATE_EVENT)

    def _subscribe_transports(self, external_ns: str) -> None:
        """Tell every transport to deliver `external_ns` ([APP-C3]).

        The forwarders ride `on_message`, which hears only what a transport hands
        over; a broker hands over only what was subscribed. Subscribing through the
        bus tells each connected transport, creates the namespace so that a transport
        connected LATER is subscribed to it by `_add_transport`, and an MQTT reconnect
        replays it. Once per name per run: stop() drops every transport, and a transport
        connected before the next start() is told nothing by `_add_transport` or by the
        bus's start(), so `_teardown_crossovers` takes the state no-op off and clears the
        record, and the next start() tells ITS transports. The event no-op stays on the
        namespace for the app's life (composebus has no unsubscribe for it; the state
        subscribe already tells the transports the name), so restarts pile up no no-op
        callback."""
        if external_ns in self._subscribed_imports:
            return
        self._subscribed_imports.add(external_ns)
        self._external_bus.subscribe(external_ns, _ignore_change)
        if external_ns not in self._import_event_noops:
            self._import_event_noops.add(external_ns)
            self._external_bus.subscribe_events(external_ns, _ignore_event)

    def _publish_discovery(self):
        """Publish discovery message on external bus listing exported namespaces (APP-C6).

        This allows the bus master to register the app's exported namespaces
        in the namespace registry (DP-CIO-23). Called at startup after
        crossover wiring, and can be re-called on transport reconnect.
        """
        exported_namespaces = list(self._exports.values())
        routed_namespaces = list(self._routes.values())
        all_external = exported_namespaces + routed_namespaces

        if all_external:
            # Engine types per exported namespace (ADDITIVE field, 2026-07-07
            # [CXC-FL-ENGINE]): lets a discovering peer show what SHAPE an
            # external signal has instead of inferring from values.
            engines: dict[str, str] = {}
            for int_ns, ext_ns in {**self._exports,
                                   **self._routes}.items():
                ns_obj = self._internal_bus.get_namespace(int_ns)
                if ns_obj is not None:
                    engines[ext_ns] = ns_obj.state_engine.engine_type
            self._external_bus.publish_event(
                "_bus/discovery",
                "discovery",
                data={
                    "app_id": self._app_id,
                    "namespaces": all_external,
                    "engines": engines,
                    "exports": dict(self._exports),
                    "routes": {k: f"BRIDGED -> {v}" for k, v in self._routes.items()},
                },
                source=self._app_id,
            )
            logger.debug(
                f"Discovery published on external bus: {len(all_external)} namespaces"
            )

    def _teardown_crossovers(self):
        """Remove the crossover forwarders (exports, imports, and _app/ routes), and the
        imports' transport record: the next start() subscribes on ITS transports."""
        for bus, cb in self._state_subs:
            bus.off_message(cb)
        self._state_subs.clear()
        for name in self._subscribed_imports:
            with contextlib.suppress(AttributeError, ValueError):
                self._external_bus.get_namespace(name).unsubscribe(_ignore_change)
        self._subscribed_imports.clear()
