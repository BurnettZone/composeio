"""liveness — the `_bus/heartbeat` publisher + receiver, SHED from the kernel.

Node-liveness is a PLUGIN (publisher + receiver), the kernel consulting it via a
sanctioned oracle hook ([CXC-CS-LIVENESS-FRESHNESS-SPLIT]). This engine
owns both halves:

  * THE PUBLISHER — `publish_heartbeat`, formerly `bus.py`'s, driven by the
    kernel's LIFECYCLE-HOOK seam: the start-hook emits a prompt beat and attaches
    the periodic beat to the process clock at the cadence `_bus/heartbeat`
    DECLARES; the stop-hook detaches it with no orphan tick.
  * THE RECEIVER — the `HeartbeatReceiver` that counts beats and answers "is
    that node still there?". The bus references it via a delegating
    `_heartbeat_rx` property, so `note_heartbeat`, `_dispatch_freshness` and the
    single-namespace freshness verdict (which legitimately stays kernel) read the
    plugin's receiver unchanged.

THE ORACLE SEAM IS UNTOUCHED. `bus.set_liveness_oracle` / the oracle consultation
in `bus.node_is_alive` are preserved exactly: the oracle is how a RICHER liveness
plugin overrides this default one, and `node_is_alive` falls back to this
engine's receiver when no oracle is set. A bare `ComposeIOBus()` is byte-identical
before/after — the receiver it consults and the beat it emits are the same, only
their code now lives here.

PROXY BEATS. One bus can also beat on behalf of other nodes (`beat_for` /
`stop_beat_for`): a hub that knows which agent sessions are live publishes one
beat per session, in exactly the wire shape a native beat has, so the existing
receiver judges each session as a node. Proxy beats ride the SAME clock tick as
the bus's own beat (one clock subscriber, not one per node). A node removed from
the set simply stops beating; there is no goodbye message, so every receiver
marks it silent after 3 declared intervals, as for a node that died.
"""
from __future__ import annotations

import logging
import threading
import time

from composebus.bus_clock import shared_clock
from composebus.freshness import HeartbeatReceiver
from composebus.namespace import Cadence
from composebus.plugin import ComposePlugin
from composebus.transport import BusMessage, MessageType

logger = logging.getLogger("composeio.plugins.liveness")


class LivenessEngine:
    """The `_bus/heartbeat` publisher + node-liveness receiver — a plugin peer.

    The publisher binds through the lifecycle-hook seam; the receiver is owned
    here and exposed to the kernel's read-path via `bus._heartbeat_rx`.
    """

    def __init__(self, bus):
        self._bus = bus
        # The receiver's default interval matches the kernel's former literal so
        # a beat that omits `interval_s` times out identically. Imported lazily
        # to keep this module free of a bus import at load time.
        from composebus.bus import BUS_HEARTBEAT_INTERVAL_S
        self.receiver = HeartbeatReceiver(
            bus._mono, default_interval_s=BUS_HEARTBEAT_INTERVAL_S)
        # D2 running-state: the kernel's `_self_is_alive` reads this to answer
        # `node_is_alive(self.bus_id)`. Flipped True by `install`, False by
        # `uninstall`, so a node whose liveness plugin was torn down stops
        # reporting ITSELF alive.
        self._installed = False
        # PROXY BEATS: node id -> wall-clock start (for val.uptime_s). Written
        # from any thread, read on the clock thread, so it is locked and the
        # tick iterates a snapshot.
        self._proxies: dict[str, float] = {}
        self._proxies_lock = threading.Lock()

    def install(self) -> None:
        """Wire onto the bus's start/stop lifecycle seam."""
        self._bus.register_start_hook(self.on_bus_start)
        self._bus.register_stop_hook(self.on_bus_stop)
        self._installed = True

    def uninstall(self) -> None:
        self._bus.unregister_start_hook(self.on_bus_start)
        self._bus.unregister_stop_hook(self.on_bus_stop)
        shared_clock().detach(self._tick)
        self._installed = False

    @property
    def is_installed(self) -> bool:
        """Whether this engine's lifecycle hooks are attached — the
        'liveness plugin is live' half of D2's self-liveness verdict."""
        return self._installed

    # --- lifecycle hooks ------------------------------------------------- #
    def on_bus_start(self, bus) -> None:
        """Fired at the site the bus starts its BusClock ticks: a prompt beat,
        then the periodic beat attached at the DECLARED cadence."""
        self._beat_all()
        ns = bus.get_namespace("_bus/heartbeat")
        if ns is None or ns.cadence is not Cadence.PERIODIC:
            return
        shared_clock().attach(self._tick, interval=ns.refresh_interval)

    def on_bus_stop(self, bus) -> None:
        """Fired at the site the bus stops its BusClock ticks — detach so no
        orphan beat survives a stopped bus."""
        shared_clock().detach(self._tick)

    def _tick(self, now: float) -> None:
        self._beat_all()

    def _beat_all(self) -> None:
        """This bus's own beat, then one beat per proxied node."""
        self.publish_heartbeat()
        for node in self.proxied_nodes:
            self.publish_heartbeat(node)

    # --- proxy beats ----------------------------------------------------- #
    @property
    def proxied_nodes(self) -> tuple[str, ...]:
        """The node ids this bus currently beats for, in the order added."""
        with self._proxies_lock:
            return tuple(self._proxies)

    def beat_for(self, node: str, *, started_at: float | None = None) -> None:
        """Beat on `node`'s behalf on every heartbeat tick from now on.

        `started_at` is the node's wall-clock start (`time.time()` units), the
        origin of its `uptime_s`; default now. Idempotent: adding a node twice
        keeps its first start. If the bus is already running, one prompt beat
        goes out at once, so a new node is alive at receivers immediately
        rather than one interval later.

        ⛔ Refuses this bus's own id: the bus already beats for itself, and a
        proxy entry would double that beat. A single explicit beat for any id,
        including the bus's own, is `publish_heartbeat(node=...)`.
        """
        if not isinstance(node, str) or not node:
            raise ValueError(f"beat_for needs a non-empty node id, got {node!r}")
        if node == self._bus.bus_id:
            raise ValueError(
                f"beat_for({node!r}) names this bus's own id; the bus already "
                f"beats for itself")
        with self._proxies_lock:
            if node in self._proxies:
                return
            self._proxies[node] = (
                time.time() if started_at is None else float(started_at))
        if self._bus.is_clock_running and self._installed:
            self.publish_heartbeat(node)

    def stop_beat_for(self, node: str) -> bool:
        """Stop beating for `node`. Returns True if it was being beaten for.
        No message is sent: receivers mark the node silent after 3 declared
        intervals with no beat."""
        with self._proxies_lock:
            return self._proxies.pop(node, None) is not None

    def heartbeat_interval(self) -> float | None:
        ns = self._bus.get_namespace("_bus/heartbeat")
        return None if ns is None else ns.refresh_interval

    # --- the send (former bus.publish_heartbeat) ------------------------- #
    def publish_heartbeat(self, node: str | None = None) -> None:
        """Publish one liveness beat: this bus's own (`node=None`), or a proxy
        beat for `node`, in the identical wire shape.

        THE PAYLOAD NAMES ITS NODE. A beat that does not say whose it is cannot
        mark a node dead; `source` carries it on the envelope and `val.node` in
        the body too, because some downstream projections drop `src`. The
        DECLARED cadence rides along so a receiver derives the timeout from what
        the publisher SAID rather than a configured copy of it.
        """
        bus = self._bus
        if node is None:
            node, started = bus.bus_id, bus._started_at
        else:
            with self._proxies_lock:
                started = self._proxies.get(node)
            if started is None:
                # A one-off beat for a node not in the proxy set.
                started = bus._started_at if node == bus.bus_id else time.time()
        bus.send_message(BusMessage(
            namespace="_bus/heartbeat",
            type=MessageType.HEARTBEAT,
            value={
                "node": node,
                "uptime_s": int(time.time() - started),
                "interval_s": self.heartbeat_interval(),
            },
            # src and val.node are the SAME id, always: a receiver keys on
            # val.node, a projection that dropped the payload keys on src.
            source=node,
            scope="global",
            sequence=bus._next_seq(node, "_bus/heartbeat"),
        ))


class LivenessPlugin(ComposePlugin):
    """Node-liveness wearing the plugin contract ([CXC-CS-PLUGIN-CONTRACT]).
    A default-loaded plugin ([CXC-CS-DEFAULT-PLUGINS]).

    ⛔ THE DEFAULT REMAINS THE FALLBACK, NOT THE ORACLE. `start` DELIBERATELY does NOT call
    `bus.set_liveness_oracle`: the oracle seat stays EMPTY so the kernel falls
    back to this plugin's own heartbeat receiver, and a RICHER liveness plugin
    can cleanly claim the single seat later to supersede this one. Occupying the
    seat here would collapse the fallback/oracle split
    ([CXC-CS-LIVENESS-FRESHNESS-SPLIT]) and force a future plugin to CONTEND for
    the slot. A guard test asserts the seat is empty for the default."""

    class Config(ComposePlugin.Config):
        pass

    name = "liveness"
    version = "1.0.0"
    default_loaded = True
    publishes = ["_bus/heartbeat"]
    subscribes = ["_bus/heartbeat"]

    def __init__(self, config=None):
        super().__init__(config)
        self._engine: "LivenessEngine | None" = None

    @property
    def engine(self) -> "LivenessEngine | None":
        return self._engine

    def start(self, bus) -> None:
        self._bus = bus
        self._engine = install_default(bus)

    def stop(self) -> None:
        if self._engine is not None:
            self._engine.uninstall()
        self._engine = None
        super().stop()


def install_default(bus) -> LivenessEngine:
    """Create + wire the default liveness engine on a bus, idempotently.

    Called by `ComposeIOBus.__init__` (so a bare bus keeps beating AND keeps a
    heartbeat receiver backing `node_is_alive`) and by `LivenessPlugin.start`
    (the standup path). Returns the bus's single engine, creating it on first
    call."""
    engine = getattr(bus, "_liveness_engine", None)
    if engine is None:
        engine = LivenessEngine(bus)
        bus._liveness_engine = engine
        engine.install()
    return engine
