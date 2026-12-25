"""Config validated BEFORE instantiation ([CXC-PC-LIFECYCLE-CONFIG]).

The same call and the same ``config:<field>: <message>`` park taxonomy as spec
87's ``validate_config`` ([CXC-CSL-CONFIG-VALIDATION]): construct
``Config(**payload)`` directly. Kept here because compose_plugins must not
depend on composeio; ``tests/test_wave2_*`` checks the two produce identical
reasons.
"""
from __future__ import annotations

from typing import Any

from pydantic import ValidationError


def not_json_reason(value: Any) -> "str | None":
    """``config:<path>: not JSON (<what>)`` for the first item of ``value`` that
    JSON cannot hold, in the order ``json.dumps`` reads it; None if there is none."""
    found = _first_not_json(value, (), set())
    if found is None:
        return None
    path, what = found
    return f"config:{'.'.join(str(p) for p in path) or '<root>'}: not JSON ({what})"


def _first_not_json(value: Any, path: tuple, above: set) -> "tuple[tuple, str] | None":
    """``above`` holds the containers that ``value`` is inside, to see a circle."""
    if isinstance(value, int) and _too_large(value):
        return path, "integer too large"
    if value is None or isinstance(value, (str, int, float)):
        return None
    if not isinstance(value, (dict, list, tuple)):
        return path, type(value).__name__
    if id(value) in above:
        return path, "circular reference"
    pairs = value.items() if isinstance(value, dict) else enumerate(value)
    above.add(id(value))
    for key, item in pairs:
        if key is not None and not isinstance(key, (str, int, float)):
            return path, f"{type(key).__name__} key"
        if isinstance(key, int) and _too_large(key):
            return path, "integer too large"
        found = _first_not_json(item, path + (key,), above)
        if found is not None:
            return found
    above.discard(id(value))
    return None


def _too_large(value: int) -> bool:
    """True when Python refuses to write ``value`` out (its limit on the digits of
    an int), so JSON cannot hold it."""
    try:
        int.__repr__(value)
    except ValueError:
        return True
    return False


def config_errors(config_model, payload: Any) -> "list[str]":
    if not isinstance(payload, dict):
        return [f"config:<root>: expected an object, got {type(payload).__name__}"]
    try:
        config_model(**payload)
        return []
    except ValidationError as exc:
        out = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
            out.append(f"config:{loc}: {err.get('msg', 'invalid')}")
        return out
