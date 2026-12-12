"""Every registered transport factory must actually CONSTRUCT its transport.

WHY THIS EXISTS (2026-08-12)
    `transport_registry` already separates the two failure modes it was written
    for: an UNKNOWN `type:` raises (a bug), and a KNOWN type whose backend is
    unreachable degrades loudly to None (an environment). What it could not
    catch is a third mode living INSIDE a factory — a factory that cannot build
    its transport at all, because it passes a keyword the constructor does not
    take.

    That is not hypothetical. `_uart` passed `baudrate=` while
    `UARTTransport.__init__` takes `baud=`, so `type: uart` raised TypeError
    from the day it was registered. `build()` caught it as "transport
    unavailable (app runs local-only)" — so a scene declaring `type: uart` ran
    local-only forever, while the log blamed missing hardware for what was a
    one-word code defect. Same silent-obedience shape the registry exists to
    remove, one layer down.

    The distinction this test enforces:
        TypeError from a factory  -> a CODE bug. Always a failure.
        OSError / ImportError     -> an ENVIRONMENT. Acceptable here; no broker,
                                     no CAN interface and no pyserial are all
                                     legitimate on a test runner.
"""
from __future__ import annotations

import importlib
import inspect

import pytest

from composeio import transport_registry as registry


#: One representative spec per registered type. Deliberately uses the SAME key
#: spellings a scene's `transports:` block would use — the point is to exercise
#: the factory's own translation from published YAML keys to constructor kwargs,
#: which is exactly where the `baudrate`/`baud` defect lived.
SPECS: dict[str, dict] = {
    "mqtt": {"type": "mqtt", "broker": "127.0.0.1", "port": 1883},
    "uart": {"type": "uart", "port": "/dev/null", "baudrate": 115200},
    "can": {"type": "can", "channel": "can0"},
    # NOTE: `config:` is a PATH to a .gen.yaml, not an inline dict — checked
    # against SyntheticTransport's signature after this test first flagged it.
    # The test was wrong, the factory was right; recorded so the next reader
    # does not "fix" the factory to match a mistaken expectation.
    "synthetic": {"type": "synthetic", "config": "/nonexistent.gen.yaml"},
    "replay": {"type": "replay", "capture": "/dev/null"},
    # ws is the LISTEN-role connector: its factory only CONSTRUCTS the
    # WSConnector object (no socket bind until start()), so a construction check
    # needs no live registry ([SPEC:CXC-WS] [CXC-WS-CONNECTOR-INTERFACE]).
    "ws": {"type": "ws", "host": "127.0.0.1", "port": 0},
    # mcp is the agent-facing LISTEN-role umbrella: its factory CONSTRUCTS the
    # MCPConnector only (the MCP SDK is imported at start(), never at build), so
    # this check needs neither the SDK nor a live registry. A LAN/loopback host
    # is REQUIRED — a world-facing bind is refused ([SPEC:CXC-MCP]
    # [CXC-MCP-CONNECTOR-INTERFACE], [DD-MCP-AUTH-GATE]).
    "mcp": {"type": "mcp", "host": "127.0.0.1", "port": 8431},
}


def test_every_registered_type_has_a_spec():
    """If someone registers a transport, it gets covered here too."""
    missing = set(registry.known_types()) - set(SPECS)
    assert not missing, (
        f"registered but untested transport type(s): {sorted(missing)}. "
        "Add a representative spec to SPECS so the factory is construction-checked."
    )


@pytest.mark.parametrize("type_name", sorted(SPECS))
def test_factory_does_not_raise_typeerror(type_name: str):
    """A factory must not mis-call its own constructor.

    We do not require the transport to be USABLE — no broker or CAN interface is
    present on a test runner. We require only that the factory can form the call.
    """
    factory = registry._FACTORIES[type_name]
    try:
        factory(SPECS[type_name], "test-app")
    except TypeError as exc:
        pytest.fail(
            f"_{type_name} factory mis-calls its constructor: {exc}\n"
            "This is a CODE defect, not an environment one: build() would swallow "
            "it as 'backend unavailable' and the app would run local-only while "
            "blaming missing hardware."
        )
    except (OSError, ImportError, ValueError):
        pass  # environment, not our concern here


#: Where each factory finds its constructor: (module, class name). The factory
#: imports the class from its module when it runs, so replacing the module's
#: attribute lets the check below see exactly the call the factory makes.
CONSTRUCTORS: dict[str, tuple[str, str]] = {
    "mqtt": ("composeio.transport_mqtt", "MQTTTransport"),
    "uart": ("composeio.transport_uart", "UARTTransport"),
    "can": ("composeio.transport_can", "CANTransport"),
    "synthetic": ("composeio.transport_synthetic", "SyntheticTransport"),
    "replay": ("composeio.transport_replay", "ReplayTransport"),
    "ws": ("composeio.transport_ws", "WSConnector"),
    "mcp": ("composeio.transport_mcp", "MCPConnector"),
}

#: Keys added to each spec so every optional keyword a factory forwards is
#: exercised: the connector id, and the MQTT credentials its factory passes only
#: when a spec carries them.
EXTRA_KEYS: dict[str, dict] = {
    "mqtt": {"transport_id": "mqtt-x", "username": "u", "password": "p"},
}

_NAMED = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _declared_keywords(cls) -> tuple[set[str], bool]:
    """The keywords `cls(...)` declares, and whether one it does not declare is
    swallowed. A constructor that takes `**kwargs` is followed along the MRO to
    the next `__init__`, which is where a transport hands the base keywords
    (`transport_id`, `actuation_allow`) on to: ActuationAllowMixin and Transport
    declare them. The walk ends at the first `__init__` without `**kwargs`; one
    that never ends swallows an undeclared keyword."""
    names: set[str] = set()
    for klass in cls.__mro__:
        init = klass.__dict__.get("__init__")
        if init is None:
            continue
        params = list(inspect.signature(init).parameters.values())[1:]  # self
        names |= {p.name for p in params if p.kind in _NAMED}
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
            return names, False
    return names, True


@pytest.mark.parametrize("type_name", sorted(SPECS))
def test_factory_kwargs_match_constructor_signature(type_name: str, monkeypatch):
    """Static cross-check: catches the defect even where a ctor is permissive.

    A constructor taking **kwargs would swallow a wrong keyword rather than
    raising, so the runtime check above could pass while the value is silently
    dropped — a baud rate ignored is worse than a baud rate rejected.

    So the factory's call is recorded, with every optional key of the spec
    set (a factory that forwards `**kwargs` included), and each keyword it
    passes must be DECLARED by the constructor or by a base it hands
    `**kwargs` on to (`_declared_keywords`), and no keyword may be swallowed.
    """
    module_name, class_name = CONSTRUCTORS[type_name]
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name)
    calls: list[tuple[tuple, dict]] = []

    def _record(*args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(module, class_name, _record)
    spec = {**SPECS[type_name], "transport_id": f"{type_name}-x",
            **EXTRA_KEYS.get(type_name, {})}
    registry._FACTORIES[type_name](spec, "test-app")

    assert len(calls) == 1, f"_{type_name} made {len(calls)} constructor calls"
    args, kwargs = calls[0]
    declared, swallows = _declared_keywords(cls)
    assert not swallows, (
        f"{class_name} takes **kwargs that no base declares: a wrong keyword "
        "would be dropped silently")
    undeclared = sorted(set(kwargs) - declared)
    assert not undeclared, (
        f"_{type_name} passes {undeclared}, which {class_name} and its bases "
        f"do not declare ({sorted(declared)})")
    inspect.signature(cls).bind_partial(*args)  # positional count
    assert kwargs.get("transport_id") == f"{type_name}-x", (
        f"_{type_name} does not pass the spec's transport_id")
