"""The door's identity on a bus: one instance per agent id, its presence and its status.

CMP-DOOR-IDENTITY [REQ-DOOR-AGENT-IDENTITY]. The Intelligence Console's settled rules
(CXC-IC-CHANNEL-INSTANCE, CXC-ICL-PRESENCE): a second door with the SAME agent id and a DIFFERENT
instance is refused and announced and never evicts the one already there. The arriving door
publishes `agent/<id>/contested` with both instances and answers every tool `contested`; it does
not publish `alive`, since that retained value is the incumbent's. A restart of the same instance
takes its id back. An incumbent whose node has beaten nowhere for three heartbeat intervals is
gone, and then the arriving door takes the id (never a live peer).
"""
from __future__ import annotations

import time

from composebus.bus import BUS_HEARTBEAT_INTERVAL_S

from composeio.agent_door.filter import utc_text

GONE_AFTER_S = 3 * BUS_HEARTBEAT_INTERVAL_S


class Identity:
    def __init__(self, agent: str, instance: str, stamp, bus_id: str, clock=time.monotonic):
        self.agent, self.instance, self._stamp, self.bus_id = agent, instance, stamp, bus_id
        self.clock = clock
        self.seen_alive: dict | None = None
        self.incumbent: dict | None = None
        self.attached_at = 0.0

    @property
    def contested(self) -> bool:
        return self.incumbent is not None

    def topic(self, leaf: str) -> str:
        return f"agent/{self.agent}/{leaf}"

    def note(self, topic: str, value, src: str) -> None:
        if topic == self.topic("alive") and src == self._stamp.source and isinstance(value, dict):
            self.seen_alive = value

    def settle(self) -> None:
        """At attach, once retained state has arrived: refuse and announce, or take the id."""
        self.attached_at = self.clock()
        seen = self.seen_alive or {}
        if seen.get("alive") and seen.get("instance") not in (None, self.instance):
            self.incumbent = seen
            self._stamp.publish(self.topic("contested"), {
                "v": 1, "agent": self.agent, "incumbent": seen.get("instance"),
                "arriving": self.instance, "since": utc_text()})
            return
        self.publish_alive(True)

    def still_contested(self, bus) -> bool:
        """True while the incumbent is there; an incumbent silent for three intervals is gone."""
        if self.incumbent is None:
            return False
        waited = self.clock() - self.attached_at >= GONE_AFTER_S
        if waited and not bus.node_is_alive(str(self.incumbent.get("bus_id"))):
            self.incumbent = None
            self.publish_alive(True)
            return False
        return True

    def publish_alive(self, alive: bool) -> None:
        self._stamp.publish(self.topic("alive"), {
            "v": 1, "agent": self.agent, "instance": self.instance, "bus_id": self.bus_id,
            "alive": alive, "since": utc_text()})
