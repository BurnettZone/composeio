"""Acceptance tests, CMP-GATEWAY-IDENTITY: the gateway fields on an envelope, relay and provenance.

Covers REQ-GW-ENVELOPE-LENGTH, REQ-GW-FIELD-REPLACED-PER-HOP, REQ-GW-ID-FROM-APP-ID,
REQ-GATEWAY-COMPOSEBUS-ALONE, REQ-RELAYED-DETERMINATION,
REQ-SOURCE-FIELD-OF-FORWARDED, REQ-WITH-GATEWAY-SEQUENCE,
REQ-TRANSPORT-MALFORMED-ENVELOPE and REQ-PRESENT-AT-RECEIVER-0-1-6.
Scenario ids are quoted in each docstring.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType, Transport
from composeio.transport_mqtt import MQTTTransport
from composeio.transport_uart import UARTTransport


_TS = 1765500000.123456  # one fixed-width timestamp for every fixture envelope


def _state(ns_name: str, **kw) -> BusMessage:
    base = dict(namespace=ns_name, type=MessageType.STATE, value=1,
                source="fx-node", timestamp=_TS, scope="global", sequence=1)
    base.update(kw)
    return BusMessage(**base)


# --------------------------------------------------------------------------- #
# REQ-GATEWAY-COMPOSEBUS-ALONE
# --------------------------------------------------------------------------- #

_IMPORT_CHECK = textwrap.dedent('''
    import sys

    class _BlockComposeio:
        """A meta-path finder that makes every import of composeio fail."""

        def find_spec(self, name, path=None, target=None):
            if name == "composeio" or name.startswith("composeio."):
                raise ImportError("composeio is blocked for this process")
            return None

    sys.meta_path.insert(0, _BlockComposeio())

    from composebus.transport import (
        BusMessage, MessageType, Transport, SeqChecker, check_gateway_id,
        claim_namespace_hash, gateway_id_for_app, is_relayed, namespace_hash,
        with_gateway,
    )
    from composebus.transport_contract import (
        GATEWAY_NODE_ID_MAX, GATEWAY_NODE_ID_MIN, TIME_RELATIONS, LinkDeclaration,
        TransportProfile, check_state_size, link_declaration, prefixes_allowed,
        require_gateway_node_id,
    )
    from composebus.bus import ComposeIOBus

    # One use of each named name, in the process that has no composeio.
    m = BusMessage(namespace="throttle/left", type=MessageType.STATE, value=1, gw="br1")
    assert is_relayed(m) is True
    assert with_gateway(m, "br2").gw == "br2"
    assert check_gateway_id("br1") == "br1"
    assert gateway_id_for_app("cockpit") == "cockpit"
    assert namespace_hash("fx/882") == 0xD6CB
    assert claim_namespace_hash({}, "fx/882") == "new"
    assert SeqChecker() is not None
    assert LinkDeclaration(max_payload_bytes=8).max_payload_bytes == 8
    assert prefixes_allowed(LinkDeclaration(max_payload_bytes=8)) is False
    assert require_gateway_node_id(12, "socketcan", True) is None
    assert tuple(TIME_RELATIONS) == ("shared", "independent")
    assert (GATEWAY_NODE_ID_MIN, GATEWAY_NODE_ID_MAX) == (12, 15)
    assert ComposeIOBus is not None and TransportProfile is not None
    assert "composeio" not in sys.modules
    print("OK")
''')


def test_scen_import_without_composeio():
    """SCEN-IMPORT-WITHOUT-COMPOSEIO.

    In a process where importing composeio raises ImportError, every
    composebus-side name of IF-BUS-KERNEL-EXTENSIONS, IF-GATEWAY-IDENTITY,
    IF-LINK-DECLARATION and IF-CAN-GATEWAY-RULES imports, and one use of each runs.
    # UNTESTABLE-AS-WRITTEN (part): "the scenarios of this spec that use them are
    # run" in that process. Running all of the gateway scenarios there would
    # re-run this suite recursively. The check here is the imports plus one call
    # of each name, not every scenario.
    """
    result = subprocess.run([sys.executable, "-c", _IMPORT_CHECK],
                            capture_output=True, text=True, timeout=180,
                            env=dict(os.environ))
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


# --------------------------------------------------------------------------- #
# REQ-GW-ENVELOPE-LENGTH
# --------------------------------------------------------------------------- #

def test_scen_envelope_fixtures_under_limit_with_gw(ns):
    """SCEN-ENVELOPE-FIXTURES-UNDER-LIMIT-WITH-GW.

    The five fixture envelopes of REQ-GW-ENVELOPE-LENGTH, each with gw
    "abcdefgh" and a fixed-width timestamp: a state float, a state string of 32
    characters, an event with data, a command and a log entry. Each serialised
    length is recorded. Each must be under 256 bytes; otherwise the failure names
    the fixture and its length.
    """
    envelopes = {
        "state float": _state(ns.throttle_left, value=12.345678, gw="abcdefgh"),
        "state string of 32 characters": _state(ns.fx_882, value="s" * 32,
                                                gw="abcdefgh"),
        "event with data": _state(ns.ev_ping, type=MessageType.EVENT,
                                  value=None, event_type="ping",
                                  data={"n": 1}, gw="abcdefgh"),
        "command": _state(ns.throttle_left_setpoint, value=1.5, gw="abcdefgh"),
        "log entry": _state(ns.x, type=MessageType.LOG_ENTRY,
                            value="a log line", gw="abcdefgh"),
    }
    # NOTE: the view gives the five fixtures by kind only. The values above are
    # this test's own, chosen to match those kinds; the spec does not state them.
    lengths = {name: len(json.dumps(msg.to_json()))
               for name, msg in envelopes.items()}
    over = {name: n for name, n in lengths.items() if n >= 256}
    assert not over, f"envelope guideline (256 bytes) breached: {over}"


def test_scen_gw_cost_in_bytes(ns):
    """SCEN-GW-COST-IN-BYTES.

    A message serialised with and without gw "12345678": the second serialised
    string is exactly 18 bytes longer than the first.
    """
    plain = json.dumps(_state(ns.throttle_left).to_json())
    tagged = json.dumps(_state(ns.throttle_left, gw="12345678").to_json())
    assert len(tagged) - len(plain) == 18


# --------------------------------------------------------------------------- #
# REQ-GW-FIELD-REPLACED-PER-HOP, REQ-GW-ID-FROM-APP-ID
# --------------------------------------------------------------------------- #

def test_scen_gw_last_of_three_bridges(ns, routes):
    """SCEN-GW-LAST-OF-THREE-BRIDGES.

    A message published by fx-node on the route ROUTE-GW-THROTTLE-LEFT-STATE is
    passed through with_gateway with "br1", "br2" and "br3", then serialised. gw
    is "br3", the serialised dict has exactly one gw key, and its length equals the
    length after the first call. Adding a key to the result's data leaves the
    original's data unchanged.
    """
    from composebus.transport import with_gateway

    route = routes["ROUTE-GW-THROTTLE-LEFT-STATE"]
    original = _state(route["from"], data={"k": 1})
    after_one = with_gateway(original, "br1")
    after_two = with_gateway(after_one, "br2")
    after_three = with_gateway(after_two, "br3")

    assert after_three.gw == "br3"
    text = json.dumps(after_three.to_json())
    assert text.count('"gw"') == 1
    assert len(text) == len(json.dumps(after_one.to_json()))

    after_three.data["added"] = 1
    assert "added" not in original.data


def test_scen_with_gateway_on_a_command_with_ttl_ms_and_present_at(ns):
    """SCEN-WITH-GATEWAY-ON-A-COMMAND-WITH-TTL-MS-AND-PRESENT-AT.

    A command on throttle/left/setpoint with ttl_ms 350 and present_at 5 s after
    bus time 1000.0 (so 1005.0). with_gateway with "br1": gw "br1", ttl_ms 350 and
    the same present_at.
    """
    from composebus.transport import with_gateway

    command = _state(ns.throttle_left_setpoint, ttl_ms=350, present_at=1005.0)
    result = with_gateway(command, "br1")
    assert result.gw == "br1"
    assert result.ttl_ms == 350
    assert result.present_at == 1005.0


def test_scen_gw_id_from_app_id():
    """SCEN-GW-ID-FROM-APP-ID.

    Four app ids: "cockpit" gives "cockpit", "Nav_1" gives "nav-1", "Nav.App 2"
    gives "navapp2", and "throttle_panel" gives "throt175" (the first 5 characters
    of "throttle-panel", then the first 3 hex digits of the SHA-256 of
    "throttle_panel"). The second call on "throttle_panel" returns the same string,
    "!!!" raises ValueError, and check_gateway_id accepts each result.
    """
    from composebus.transport import check_gateway_id, gateway_id_for_app

    assert gateway_id_for_app("cockpit") == "cockpit"
    assert gateway_id_for_app("Nav_1") == "nav-1"
    assert gateway_id_for_app("Nav.App 2") == "navapp2"
    panel = gateway_id_for_app("throttle_panel")
    assert panel == "throt175"
    assert gateway_id_for_app("throttle_panel") == panel
    with pytest.raises(ValueError):
        gateway_id_for_app("!!!")
    for gw in ("cockpit", "nav-1", "navapp2", panel):
        assert check_gateway_id(gw) == gw


# --------------------------------------------------------------------------- #
# REQ-TRANSPORT-MALFORMED-ENVELOPE
# --------------------------------------------------------------------------- #

def test_scen_malformed_envelopes_at_an_mqtt_and_a_uart_transport(ns):
    """SCEN-MALFORMED-ENVELOPES-AT-AN-MQTT-AND-A-UART-TRANSPORT.

    [REQ-TRANSPORT-MALFORMED-ENVELOPE]: the UART half is dropped, since the UART frame carries no gw, ttl_ms
    or present_at. The MQTT half: an MQTTTransport attached as the global connector
    of a bus, not connected, with a subscriber on throttle/left. Four envelopes for
    a STATE on that name: a valid one, one with gw "123456789", one with ttl_ms -1,
    and one with present_at "soon". They reach the transport's receive path in the
    order refused, refused, refused, valid. Exactly one STATE reaches the
    subscriber, and malformed reads 3. A UARTTransport exposes malformed 0 at
    construction.
    """
    valid = _state(ns.throttle_left).to_json()
    refused = [dict(valid, gw="123456789"), dict(valid, ttl_ms=-1),
               dict(valid, present_at="soon")]

    bus = ComposeIOBus(bus_id="gw-malformed-mqtt")
    mqtt = MQTTTransport()
    bus.attach_connector(mqtt, "global")

    received: list = []
    mqtt.subscribe(ns.throttle_left, received.append)

    for payload in (*refused, valid):
        mqtt._on_message(None, None, SimpleNamespace(
            topic=f"composeio/{ns.throttle_left}",
            payload=json.dumps(payload).encode(), retain=False, properties=None))

    assert len(received) == 1
    assert mqtt.malformed == 3
    # [REQ-TRANSPORT-MALFORMED-ENVELOPE]: the UART transport still exposes malformed, at 0.
    assert UARTTransport(baud=115200).malformed == 0


# --------------------------------------------------------------------------- #
# REQ-PRESENT-AT-RECEIVER-0-1-6
# --------------------------------------------------------------------------- #

class _FeedTransport(Transport):
    """A receiving transport the test feeds by hand: deliver(msg) hands msg to the bus."""

    def __init__(self):
        super().__init__()
        self._callbacks: list = []

    def send(self, message):
        return None

    def subscribe(self, namespace, callback):
        return None

    def subscribe_all(self, callback):
        self._callbacks.append(callback)

    def unsubscribe(self, namespace, callback):
        return None

    def start(self):
        return None

    def stop(self):
        return None

    @property
    def is_connected(self) -> bool:
        return True

    def deliver(self, msg):
        for cb in list(self._callbacks):
            cb(msg)


def test_scen_present_at_on_a_0_1_6_receiver(ns):
    """SCEN-PRESENT-AT-ON-A-0-1-6-RECEIVER.

    A 0.1.6 bus at bus time 1000.0 with a subscriber on throttle/left. A STATE on
    that name arrives with present_at 5 s after bus time at receipt (1005.0). The
    subscriber receives it at once, before present_at, and nothing is dropped.
    """
    bus = ComposeIOBus(bus_id="gw-receiver", clock=lambda: 1000.0)
    feed = _FeedTransport()
    bus.attach_connector(feed, "global")

    got: list = []

    def _record(msg):
        if msg.namespace == ns.throttle_left:
            got.append(msg)

    bus.on_message(_record)
    bus.start(announce_time=False)
    try:
        feed.deliver(_state(ns.throttle_left, present_at=1005.0))
        assert len(got) == 1
    finally:
        bus.stop()


# --------------------------------------------------------------------------- #
# REQ-RELAYED-DETERMINATION, REQ-SOURCE-FIELD-OF-FORWARDED, REQ-WITH-GATEWAY-SEQUENCE
# --------------------------------------------------------------------------- #

def test_scen_relayed_by_gw(routes):
    """SCEN-RELAYED-BY-GW.

    A command on the setpoint namespace of ROUTE-GW-THROTTLE-SETPOINT-COMMAND, once
    with gw "br1", once with gw "" and no data, and once with gw "" and data
    {"relayed": True}. is_relayed is true for the first and third, false for the
    second.
    """
    from composebus.transport import is_relayed

    name = routes["ROUTE-GW-THROTTLE-SETPOINT-COMMAND"]["from"]
    with_gw = _state(name, gw="br1")
    no_mark = _state(name, gw="")
    legacy = _state(name, gw="", data={"relayed": True})
    assert is_relayed(with_gw) is True
    assert is_relayed(no_mark) is False
    assert is_relayed(legacy) is True


def test_scen_source_after_three_bridges(ns, routes):
    """SCEN-SOURCE-AFTER-THREE-BRIDGES (acceptance test R3).

    A message with source fx-node and seq 41, passed through with_gateway three
    times as in SCEN-GW-LAST-OF-THREE-BRIDGES, compared with the original: source
    is fx-node, gw names the third bridge, and namespace, type, value, scope and
    seq are equal to the original's. The original still has gw "".
    """
    from composebus.transport import with_gateway

    route = routes["ROUTE-GW-THROTTLE-LEFT-STATE"]
    original = _state(route["from"], sequence=41)
    result = original
    for gw in ("br1", "br2", "br3"):
        result = with_gateway(result, gw)

    assert result.source == "fx-node"
    assert result.gw == "br3"
    assert result.namespace == original.namespace
    assert result.type == original.type
    assert result.value == original.value
    assert result.scope == original.scope
    assert result.sequence == original.sequence == 41
    assert original.gw == ""


def test_scen_seq_unchanged_by_with_gateway(ns):
    """SCEN-SEQ-UNCHANGED-BY-WITH-GATEWAY.

    A message with seq 41: with_gateway is applied and the result has seq 41.
    """
    from composebus.transport import with_gateway

    message = _state(ns.throttle_left, sequence=41)
    assert with_gateway(message, "br1").sequence == 41
