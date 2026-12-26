"""One attached bus: its own bus client, rings, rules, inbox, directory and identity.

CMP-DOOR-SERVER. A tool on one bus touches no connection of another ([REQ-DOOR-BUS-SCOPE]). The
attachment hears every message of its bus from attach (one pattern subscription to all traffic,
then the bus's message stream) and hands each to the rings, the directory, the identity and,
for a message the door did not send itself, the filter.
"""
from __future__ import annotations

import logging
import threading
import time

from composebus.bus import ComposeIOBus

from composeio import transport_registry
from composeio.agent_door.directory import Directory
from composeio.agent_door.filter import Filter
from composeio.agent_door.identity import Identity
from composeio.agent_door.observer import Inbox, Observer
from composeio.agent_door.stamp import Stamp

logger = logging.getLogger("composeio.agent_door")

#: The door's bus is a CLIENT of the bus it attaches to: it beats (liveness, which `contested`
#: needs) but puts no second publisher on `_bus/time` (composebus DEFAULT_PLUGINS).
CLIENT_PLUGINS = ("state_manager", "discovery", "liveness", "log")


def _hear(ns_name, new_val, old_val) -> None:
    """A pattern subscriber that does nothing: its job is to make the transport deliver."""


class BusAttachment:
    def __init__(self, config, bus_config):
        self.id, self.limits = bus_config.id, config.limits
        self.transport_spec = bus_config.transport
        self.bus = ComposeIOBus(bus_id=f"door-{config.agent}-{config.instance}",
                                default_plugins=CLIENT_PLUGINS)
        self.stamp = Stamp(self.bus, config.stamp)
        self.observer = Observer(self.limits)
        self.inbox = Inbox(self.limits)
        self.filter = Filter(self.limits, self.inbox, self.stamp, config.stamp)   # notice/agent-<id>/<kind>
        self.directory = Directory(self.bus)
        self.identity = Identity(config.agent, config.instance, self.stamp, self.bus.bus_id)
        self.lock = threading.RLock()
        self.transport = None
        self.refusals: dict[str, int] = {}
        self._status_at = 0.0
        self._status_sent: dict | None = None
        self._settled = False   # the filter runs only once the id is taken or refused

    @property
    def connected(self) -> bool:
        return self.transport is not None and bool(self.transport.is_connected)

    def attach(self) -> None:
        """Connect, hear everything, let retained state arrive, then take the id or refuse."""
        self.transport = transport_registry.build(self.transport_spec, app_id=self.bus.bus_id)
        if self.transport is None:
            logger.warning("bus %r: its transport is unreachable; the door is not attached to it", self.id)
            return
        self.bus.attach_connector(self.transport, "global")
        self.bus.on_message(self._arrive)
        self.bus.start()
        self.bus.subscribe_pattern("*", _hear)
        time.sleep(self.limits.settle_s)
        with self.lock:
            self.identity.settle()
            self._settled = True
            if not self.identity.contested:
                self.publish_status()

    def detach(self) -> None:
        if self.transport is None:
            return
        with self.lock:
            if self.connected and not self.identity.contested:
                self.identity.publish_alive(False)
        self.bus.off_message(self._arrive)
        self.bus.stop()
        self.transport.stop()

    def _arrive(self, msg) -> None:
        with self.lock:
            entry = self.observer.record(msg)
            value = getattr(msg, "value", None)
            self.identity.note(msg.namespace, value, msg.source)
            for tell_topic in self.directory.note(msg.namespace, value):
                self.bus.declare_command(tell_topic)
            if msg.namespace == self.identity.topic("rules") and entry["type"] == "state":
                self.filter.load(value)
            if self._settled and msg.source != self.stamp.source and not self.identity.contested:
                self.filter.apply(self.id, entry)
                self._status_if_due()

    def status(self) -> dict:
        return {"v": 1, "agent": self.identity.agent, "instance": self.identity.instance,
                "bus": self.id, "connected": self.connected, "contested": self.identity.contested,
                "rules": len(self.filter.rules), "inbox": len(self.inbox.items),
                "dropped": {"rate": self.filter.dropped_by_rate, "inbox": self.inbox.dropped,
                            "rings": sum(r.dropped for r in self.observer.rings.values())},
                "notices": self.filter.notices_sent, "refusals": dict(self.refusals)}

    def publish_status(self) -> None:
        """`agent/<id>/status`: at attach, after a rule change, and from traffic when it changed."""
        status = self.status()
        self._status_at, self._status_sent = time.monotonic(), status
        self.stamp.publish(self.identity.topic("status"), status)

    def _status_if_due(self) -> None:
        if time.monotonic() - self._status_at >= self.limits.status_every_s and self.status() != self._status_sent:
            self.publish_status()
