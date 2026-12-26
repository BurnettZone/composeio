"""The ONE place the door publishes ([REQ-DOOR-EMIT-STAMP], CMP-DOOR-SERVER).

Every message the door puts on a bus (an emit, its presence, status and rules, a notice) goes
through `Stamp.publish`, whose source is `agent-<id>` from the launch configuration. No tool has
an argument that names a source, and a scan test fails on any other publish call in the package.
"""
from __future__ import annotations


class Stamp:
    """Publishes on one bus as `agent-<id>`."""

    def __init__(self, bus, source: str):
        self._bus, self.source = bus, source

    def publish(self, topic: str, value) -> None:
        """One STATE message; the bus's own rules decide whether it is retained (a command
        namespace is never retained) and who may publish."""
        self._bus.publish_state(topic, value, source=self.source)
