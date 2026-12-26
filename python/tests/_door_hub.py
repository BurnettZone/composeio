"""An in-process broker for the agent-door tests ([SPEC:CXC-AGENT-DOOR]): MQTT's rules, no network.

Like a broker, and unlike a shared in-process transport, the hub hands a port ONLY what it
subscribed to (an exact name, a bus pattern `prefix/*` or `*`), KEEPS the last retained value of
a name (a STATE or a HEARTBEAT, unless the bus marked it `retain = False`, as MQTT's
RETAIN_BY_TYPE does) and hands it to a later subscriber with `retained = True`. It never echoes a
message to its sender (MQTT v5 noLocal). Every message any port sends is in `Hub.log`, in order,
with its sender and its retain flag: the recording broker the scenarios name.

Delivery is synchronous, on the sender's thread, so a test reads the result on the next line.
A port that is `down` neither sends nor receives: a process that was killed without stopping.
"""
from __future__ import annotations

import copy
import json

from composebus.transport import BusMessage, MessageType, Transport

_RETAINED_TYPES = (MessageType.STATE, MessageType.HEARTBEAT)


def bus_pattern_matches(pattern: str, name: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("/*"):
        return name.startswith(pattern[:-1])
    return pattern == name


class Hub:
    def __init__(self) -> None:
        self.ports: list[HubPort] = []
        self.retained: dict[str, dict] = {}
        self.log: list[dict] = []

    def port(self, name: str) -> "HubPort":
        return HubPort(self, name)

    def place_retained(self, namespace: str, value, source: str = "someone") -> None:
        """A retained value already on the broker, as if published before anyone came."""
        msg = BusMessage(namespace=namespace, type=MessageType.STATE, value=value, source=source)
        self.retained[namespace] = msg.to_json()

    def publish(self, frm: "HubPort", msg: BusMessage) -> None:
        wire = msg.to_json()
        retain = msg.type in _RETAINED_TYPES and getattr(msg, "retain", True)
        self.log.append({"from": frm.name, "retain": retain, **copy.deepcopy(wire)})
        if retain:
            self.retained[msg.namespace] = wire
        for port in list(self.ports):
            if port is not frm and port.up and port.wants(msg.namespace):
                port.deliver(wire, retained=False)

    def messages(self, source: str | None = None, namespace: str | None = None) -> list[dict]:
        return [m for m in self.log if (source is None or m["src"] == source)
                and (namespace is None or m["ns"] == namespace)]


class HubPort(Transport):
    """One connection to the hub."""

    echoes_own_sends = False
    kind = "hub"

    def __init__(self, hub: Hub, name: str) -> None:
        super().__init__()
        self.hub, self.name = hub, name
        self.subs: set[str] = set()
        self.patterns: set[str] = set()
        self.alls: list = []
        self.up = False
        self.sub_calls: list[str] = []
        hub.ports.append(self)

    def wants(self, namespace: str) -> bool:
        return namespace in self.subs or any(bus_pattern_matches(p, namespace) for p in self.patterns)

    def deliver(self, wire: dict, retained: bool) -> None:
        msg = BusMessage.from_json(json.loads(json.dumps(wire)))
        msg.retained = retained
        for cb in list(self.alls):
            cb(msg)

    def _replay(self, match) -> None:
        for name, wire in list(self.hub.retained.items()):
            if match(name):
                self.deliver(wire, retained=True)

    # --- Transport ------------------------------------------------------------------ #
    def send(self, message: BusMessage):
        if self.up:
            self.hub.publish(self, message)

    def subscribe(self, namespace, callback):
        self.sub_calls.append(namespace)
        if namespace not in self.subs:
            self.subs.add(namespace)
            if self.up:
                self._replay(lambda n: n == namespace)

    def subscribe_pattern(self, pattern):
        self.sub_calls.append(pattern)
        if pattern not in self.patterns:
            self.patterns.add(pattern)
            if self.up:
                self._replay(lambda n: bus_pattern_matches(pattern, n))

    def subscribe_all(self, callback):
        self.alls.append(callback)

    def unsubscribe(self, namespace, callback):
        pass

    def start(self):
        if not self.up:
            self.up = True
            self._replay(self.wants)

    def stop(self):
        self.up = False

    @property
    def is_connected(self) -> bool:
        return self.up


# --------------------------------------------------------------------------------------- #
# A door bus of `type: door-hub` reaches the hub named in its spec, through the same registry
# (composeio.transport_registry) that builds an mqtt transport, so no door code knows the hub.
# The test fixture puts the factory in with monkeypatch, so the registry is as it was after the
# test (test_transport_registry_constructs checks every registered type).
# --------------------------------------------------------------------------------------- #
HUBS: dict[str, Hub] = {}


def hub_factory(spec: dict, app_id: str) -> HubPort:
    return HUBS[spec["hub"]].port(app_id)
