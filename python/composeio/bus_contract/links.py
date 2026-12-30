"""The link declarations (spec 109: REQ-BCC-LINK-DECLARATION, REQ-BCC-TRANSPORT-SEAM; LINK-BCC-MQTT,
LINK-BCC-CAN-CLASSIC; the UART and inter-process links are LINK- nodes of spec 111).

`shipped_transport(kind)` gives an unopened transport of IF-BCC-TRANSPORT for each link the
contract ships, whose `declaration()` uses the key names of its LINK- node. MQTT is the transport
this package carries in full (`mqtt.MqttTransport`); for CAN, UART and the inter-process channel the
object here carries the declaration only: the CAN, UART and peer transports of composeio are not yet
transports of IF-BCC-TRANSPORT. `carry_refusal` is what a bridge asks before it carries a message
of one kind over a link: a link that declares nothing is read as the weakest, and a refusal names
each field the link must declare.
"""
from __future__ import annotations

from .constants import LINK_KINDS

REQUIRED_FIELDS = ("max-payload-bytes", "carried-kinds")
_NOT_LOG = [k for k in LINK_KINDS if k != "CK-LOG"]

#: The declarations of LINK-BCC-CAN-CLASSIC, and of spec 111's UART and inter-process links
#: (whose largest message is `unknown` there).
DECLARATIONS = {
    "can": {"transport": "can", "max-payload-bytes": 8, "carried-kinds": list(_NOT_LOG),
            "retains-state": "no", "carries-identity": "yes", "carries-seq": "no",
            "carries-source": "no"},
    "uart": {"transport": "uart", "max-payload-bytes": 252, "carried-kinds": list(_NOT_LOG)},
    "ipc": {"transport": "ipc", "max-payload-bytes": None, "carried-kinds": list(LINK_KINDS)},
}


class DeclaredLink:
    """An unopened transport that answers `declaration()`; it opens no link."""

    def __init__(self, kind: str):
        self.transport_id = f"{kind}:unopened"
        self._declaration = DECLARATIONS[kind]

    def declaration(self) -> dict:
        return {k: list(v) if isinstance(v, list) else v for k, v in self._declaration.items()}

    def connect(self, params, will):
        raise NotImplementedError(f"{self.transport_id} carries its declaration only")

    def disconnect(self):
        return None

    def send(self, message, qos, retain):
        return False

    def subscribe(self, filter):
        return None

    def unsubscribe(self, filter):
        return None

    def on_message(self, callback):
        return None

    def on_link(self, callback):
        return None


def shipped_transport(kind: str):
    if kind == "mqtt":
        from .mqtt import MqttTransport
        return MqttTransport("localhost")
    if kind not in DECLARATIONS:
        raise ValueError(f"no shipped link of kind {kind!r}; the kinds are mqtt, {', '.join(DECLARATIONS)}")
    return DeclaredLink(kind)


def undeclared_fields(declaration) -> list:
    declaration = declaration or {}
    return [f for f in REQUIRED_FIELDS if declaration.get(f) in (None, "unknown", "")]


def carry_refusal(declaration, kind: str) -> str | None:
    """None when the link declares both fields and carries `kind`; else the refusal, naming each
    undeclared field (a link that declares no kinds is read as carrying none)."""
    missing = undeclared_fields(declaration)
    if missing:
        return (f"refused: {kind} is not carried over a link that does not declare "
                f"{' and '.join(missing)}; the link must declare {' and '.join(missing)}")
    if kind not in declaration["carried-kinds"]:
        return f"refused: the link declares carried-kinds without {kind}"
    return None
