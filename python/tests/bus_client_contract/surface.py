"""The ONE seam between the acceptance tests of spec 109 (the bus client contract) and the Python client.

The spec names the operations (IF-BCC-CLIENT-SURFACE, IF-BCC-TRANSPORT) and leaves their Python
spelling, the module they live in and several test hooks to the implementation.  Every such choice is
made HERE and nowhere else, so the class bodies can be written to it, or this file re-bound, without
touching a test.  Each choice is marked CHOICE.
"""
from __future__ import annotations

import importlib

# CHOICE: the contract client lives in this module; the conformance tooling in its submodule.
CORE = "composeio.bus_contract"
TOOLING = CORE + ".conformance"


def core():
    return importlib.import_module(CORE)


def tooling():
    return importlib.import_module(TOOLING)


def make_client(client_id=None, *, transport=None, broker=None, clock=None, **options):
    """CHOICE: `Client(config, *, transport=None, clock=None)`.

    `config` is a mapping with the keys of IF-BCC-CLIENT-CONFIG (`client_id`, `broker`, `export`,
    `import`) plus CHOICE keys for what the scenarios set and that table does not name:
    `publish_limit_bytes`, `receive_limit_bytes`, `subscription_capacity`, `pattern_subscriptions`,
    `tick_ms` (spelled as IF-BCC-HEALTH-BODY), `heartbeat_interval_s`, `event_buffer` (events held
    per name), `manual_delivery` (handlers run only in `drain()`), `link_probe` (callable -> bool),
    `will_override` (a planted will, to be refused), `transport_id` is read from the transport.
    With no `transport` the client uses MQTT to `broker`.  With no `clock` it uses the real one.
    """
    config = dict(options)
    if client_id is not None:
        config["client_id"] = client_id
    if broker is not None:
        config["broker"] = broker
    return core().Client(config, transport=transport, clock=clock)


def accepted(result):
    """CHOICE: publish and subscribe return an object with `.accepted`; a refused subscription too."""
    return bool(result.accepted)


def field(message, name):
    """CHOICE: a delivered message has the IF-BCC-DELIVERED-MESSAGE fields as attributes."""
    return getattr(message, name)


def internal_subscribe(client, name, handler):
    """CHOICE: the internal bus is `client.internal`, with `subscribe`, `publish_state`,
    `publish_event` and `forward`.  `client.subscribe` is the subscription to a bus name."""
    return client.internal.subscribe(name, handler)


def internal_publish(client, name, value):
    return client.internal.publish_state(name, value)


def internal_publish_event(client, name, tag, data):
    return client.internal.publish_event(name, tag, data)


def forward(client, delivered):
    """CHOICE: a module re-publishes a delivered message on the internal bus, keeping its marks."""
    return client.internal.forward(delivered)


def publish_state_from_module(client, module, name, value):
    """CHOICE: `client.module(name)` is a module's handle on its client."""
    return client.module(module).publish_state(name, value)


def publish_event_from_module(client, module, name, tag, data):
    return client.module(module).publish_event(name, tag, data)


def publish_event_retained(client, name, tag, data):
    """CHOICE: asking for a retained event is `publish_event(..., retain=True)`; it is refused."""
    return client.publish_event(name, tag, data, retain=True)


def drain(client):
    """CHOICE: with `manual_delivery`, `drain()` runs the handlers for everything that is waiting."""
    client.drain()


def verdict_of(client, name):
    """CHOICE: `verdict(name)` returns an object with `.verdict`, `.cause`, `.suspended_until`."""
    v = client.verdict(name)
    return v.verdict, v.cause


def suspended_until(client, name):
    """CHOICE: in the clock's `now()` seconds, or None."""
    return client.verdict(name).suspended_until


def derive_client_id(prefix, hardware_address):
    """CHOICE: `derive_client_id(prefix, "00:00:5E:00:53:2A")`."""
    return core().derive_client_id(prefix, hardware_address)


def limits():
    """CHOICE: `LIMITS`, a mapping from the row name of CFG-BCC-LIMITS to the constant, in the
    table's unit."""
    return core().LIMITS


def wire_codes():
    """CHOICE: `WIRE_CODES`, a mapping from the row name of CFG-BCC-WIRE-CODES to the code; a
    link kind's code is its name (the row name); the reserved row is the tuple of 10 to 15."""
    return core().WIRE_CODES


def shipped_transport(kind):
    """CHOICE: `shipped_transport(kind)` for "mqtt", "can", "uart", "ipc": an unopened transport of
    IF-BCC-TRANSPORT whose `declaration()` uses the key names of a LINK- node."""
    return core().shipped_transport(kind)


def carry_over_link(transport, kind):
    """CHOICE: what a bridge asks before it carries a message of `kind` (a CK- row name):
    `carry_refusal(declaration, kind)` gives None, or the refusal text naming the undeclared fields."""
    return core().carry_refusal(transport.declaration(), kind)


def gnomon_source_publishers():
    """CHOICE: `SOURCE_PUBLISHERS`, the "file:line" sites of x-publishers-of-source."""
    return core().SOURCE_PUBLISHERS
