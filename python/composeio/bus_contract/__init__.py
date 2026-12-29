"""The bus client contract (spec 109, SPEC:BUS-CLIENT-CONTRACT, 0.1 draft r4.1): the Python client.

    from composeio.bus_contract import Client
    client = Client({"client_id": "app-1", "broker": "broker.example"})
    client.start()
    client.publish_state("office_lights", 1)

`Client(config, *, transport=None, clock=None)`: with no transport it speaks MQTT 5 to `broker`
(LINK-BCC-MQTT); any object with the operations of IF-BCC-TRANSPORT can stand in its place. With no
clock it runs its timers on a clock of its own. The generated conformance table and its checks are
`composeio.bus_contract.conformance`.
"""
from __future__ import annotations

from .client import Client, InternalBus, Module, Result
from .clock import RealClock
from .constants import LIMITS, SOURCE_PUBLISHERS, WIRE_CODES
from .delivery import Subscription
from .envelope import Delivered
from .links import carry_refusal, shipped_transport
from .liveness import Verdict
from .names import derive_client_id

CONTRACT_VERSION = "0.1"

__all__ = [
    "CONTRACT_VERSION", "Client", "Delivered", "InternalBus", "LIMITS", "Module", "RealClock",
    "Result", "SOURCE_PUBLISHERS", "Subscription", "Verdict", "WIRE_CODES", "carry_refusal",
    "derive_client_id", "shipped_transport",
]
