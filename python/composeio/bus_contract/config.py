"""The configuration a client reads (IF-BCC-CLIENT-CONFIG and the keys the scenarios set).

A key outside this table is refused at construction, naming it, so a misspelt key is never a
silent default. The control spec's keys are hooks: read and kept, with no behaviour here."""
from __future__ import annotations

import math
import uuid

from .constants import LIMITS
from .names import check_client_id, derive_client_id, is_verdict_name, name_problem

DEFAULTS = {
    "client_id": None, "broker": None, "export": (), "import": (),
    "publish_limit_bytes": 65536, "receive_limit_bytes": 65536, "subscription_capacity": 1024,
    "pattern_subscriptions": True, "tick_ms": None,
    "heartbeat_interval_s": LIMITS["L-HEARTBEAT-INTERVAL"], "event_buffer": 16,
    "manual_delivery": False, "link_probe": None, "will_override": None,
}
#: Keys of the control spec (not yet written): accepted and kept as built today.
CONTROL_HOOKS = ("control_sources", "allow_broadcast_control", "config_source", "actuator_guard")
#: (key, floor) of the integer keys that have one (REQ-BCC-CAPACITY-STATED).
FLOORS = (("publish_limit_bytes", LIMITS["L-PUBLISH-MIN"]),
          ("receive_limit_bytes", LIMITS["L-RECEIVE-MIN"]),
          ("subscription_capacity", LIMITS["L-SUBS-MIN"]), ("event_buffer", 1))


def read_config(config) -> dict:
    given = dict(config or {})
    unknown = sorted(set(given) - set(DEFAULTS) - set(CONTROL_HOOKS))
    if unknown:
        raise ValueError(f"unknown configuration key(s) {unknown}; the keys are {sorted(DEFAULTS)}")
    cfg = {**DEFAULTS, **given}
    cfg["client_id"] = _client_id(cfg["client_id"])
    for key, floor in FLOORS:
        _at_least(cfg, key, floor)
    _positive(cfg, "heartbeat_interval_s")
    if cfg["tick_ms"] is not None:
        _positive(cfg, "tick_ms")
    cfg["export"] = [check_uplink_name(n) for n in cfg["export"]]
    cfg["import"] = [check_uplink_name(n) for n in cfg["import"]]
    return cfg


def _client_id(given):
    if given is None:
        return derive_client_id("py", uuid.getnode())
    return check_client_id(given)


def _at_least(cfg, key, floor):
    value = cfg[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < floor:
        raise ValueError(f"{key} is an integer of at least {floor}, not {value!r}")


def _positive(cfg, key):
    """A finite number above 0, whose three-fold (the bound a receiver judges it by) is finite."""
    value = cfg[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0 or \
            not math.isfinite(value * LIMITS["L-LIVENESS-MULT"]):
        raise ValueError(f"{key} is a finite number above 0, not {value!r}")


def check_uplink_name(name) -> str:
    """REQ-BCC-UPLINK-EXPORT: a verdict name is never on an uplink list; a list holds names."""
    if is_verdict_name(name):
        raise ValueError(f"{name!r} is a verdict name and is never exported or imported")
    problem = name_problem(name)
    if problem:
        raise ValueError(f"{name!r} cannot be on an uplink list: {problem}")
    return name
