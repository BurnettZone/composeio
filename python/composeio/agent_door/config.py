"""The door's launch configuration and its numbered limits ([CFG-DOOR-DEFAULTS]).

`door.yaml`:

    agent: a1                    # D-01: required; the stamp is agent-<agent>, at most 64 characters
    instance: <harness session>  # optional: stable across a restart of the same instance
    buses:                       # D-02: at least one; the transport has the shape of app.transports[]
      - id: shop
        transport: {type: mqtt, broker: localhost, port: 1883}

The identity comes from here alone, never from a tool call ([REQ-DOOR-AGENT-IDENTITY]). With no
`instance`, COMPOSEIO_AGENT_INSTANCE is read, and without it a new one is made for this process.
"""
from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field

import yaml

AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
BUS_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
INSTANCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
STAMP_MAX = 64


@dataclass(frozen=True)
class Limits:
    """D-03 to D-07 and D-12. Every value is a starting value: measure TBD (Q-DOOR-HISTORY-DEFAULTS)."""

    ring_messages: int = 100            # D-03, per topic
    ring_bytes: int = 262144            # D-04, per topic
    bus_bytes: int = 8 * 1024 * 1024    # D-04, per bus: the oldest across the bus's rings goes first
    call_messages: int = 50             # D-05, one observe
    call_bytes: int = 32768             # D-05, one observe
    inbox_messages: int = 256           # D-06, per bus
    inbox_bytes: int = 262144           # D-06, per bus
    notice_rate_per_min: int = 6        # D-07, per `notice` rule (a `queue` rule has none)
    emit_bytes: int = 65536             # D-12, an emitted value as UTF-8 JSON
    settle_s: float = 0.5               # attach: how long retained state may take to arrive
    status_every_s: float = 10.0        # the most often traffic re-publishes a changed status


@dataclass(frozen=True)
class BusConfig:
    id: str
    transport: dict


@dataclass(frozen=True)
class DoorConfig:
    agent: str
    buses: tuple
    instance: str = field(default_factory=lambda: _default_instance())
    limits: Limits = field(default_factory=Limits)

    @property
    def stamp(self) -> str:
        return f"agent-{self.agent}"


def _default_instance() -> str:
    return os.environ.get("COMPOSEIO_AGENT_INSTANCE") or secrets.token_hex(6)


class DoorConfigError(ValueError):
    """A launch configuration the door refuses to start with."""


def _bus(entry, seen: set) -> BusConfig:
    if not isinstance(entry, dict) or not isinstance(entry.get("transport"), dict):
        raise DoorConfigError(f"a bus is {{id, transport: {{type, ...}}}}, got {entry!r}")
    bus_id = entry.get("id")
    if not isinstance(bus_id, str) or not BUS_ID.fullmatch(bus_id) or bus_id in seen:
        raise DoorConfigError(f"bus id {bus_id!r}: [a-z][a-z0-9_-]{{0,31}}, unique")
    seen.add(bus_id)
    return BusConfig(bus_id, dict(entry["transport"]))


def make_config(data: dict, limits: Limits | None = None) -> DoorConfig:
    """A DoorConfig from the mapping of a door.yaml, checked."""
    if not isinstance(data, dict):
        raise DoorConfigError("the configuration is a mapping")
    agent = data.get("agent")
    if not isinstance(agent, str) or not AGENT_ID.fullmatch(agent) or len(f"agent-{agent}") > STAMP_MAX:
        raise DoorConfigError(f"agent {agent!r}: [A-Za-z0-9][A-Za-z0-9_-]*, and agent-<id> at most {STAMP_MAX}")
    seen: set = set()
    buses = tuple(_bus(e, seen) for e in data.get("buses") or [])
    if not buses:
        raise DoorConfigError("at least one bus")
    instance = data.get("instance") or _default_instance()
    if not isinstance(instance, str) or not INSTANCE.fullmatch(instance):
        raise DoorConfigError(f"instance {instance!r}: [A-Za-z0-9][A-Za-z0-9_-]{{0,63}}")
    return DoorConfig(agent=agent, buses=buses, instance=instance, limits=limits or Limits())


def load_config(path: str) -> DoorConfig:
    with open(path, encoding="utf-8") as f:
        return make_config(yaml.safe_load(f))
