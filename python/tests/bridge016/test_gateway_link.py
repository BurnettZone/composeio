"""Acceptance tests, CMP-GATEWAY-IDENTITY: the link declaration and the built-in transports' rates.

Covers REQ-LINK-DECLARATION-FIELDS, -CARRIES-GW, -CARRIES-IDENTITY,
-CLOCK-SHARED, -UNKNOWN-VALUE and -VALUE-RANGE, REQ-TRANSPORT-DECLARED-RATES.
Scenario ids are quoted in each docstring. Names that exist only in 0.1.6 are
imported inside the test that uses them.
"""

from __future__ import annotations

import pytest

from composebus.transport import Transport
from composeio.transport_mqtt import MQTTTransport
from composeio.transport_uart import UARTTransport

#: The 18 fields of LinkDeclaration: the 17 of IF-LINK-DECLARATION, and media_bytes_per_s, which
#: spec 108 (IF-MEDIA-LINK-DECLARATION) adds as the 18th.
LINK_FIELDS = (
    "max_payload_bytes", "max_send_msgs_per_s", "max_receive_msgs_per_s",
    "ordered", "lossy", "retains_state", "typical_latency_ms",
    "carries_identity", "carries_source", "carries_seq", "carries_present_at",
    "rate_limited", "replays_after_outage", "carried_kinds", "max_hold_s",
    "carries_gw", "clock_shared", "media_bytes_per_s",
)


def _stub_with_profile(profile):
    from composebus.transport import Transport

    class _Stub(Transport):
        def send(self, message):
            return None

        def subscribe(self, namespace, callback):
            return None

        def subscribe_all(self, callback):
            return None

        def unsubscribe(self, namespace, callback):
            return None

        def start(self):
            return None

        def stop(self):
            return None

        @property
        def is_connected(self):
            return True

    stub = _Stub()
    if profile is not None:
        stub.profile = profile
    return stub


def test_scen_link_declaration_all_fields():
    """SCEN-LINK-DECLARATION-ALL-FIELDS.

    A declaration built with test values for all 18 fields (17, and spec 108's
    media_bytes_per_s) reads each field back as given, and unknown_fields() is empty.
    """
    from composebus.transport_contract import LinkDeclaration

    given = {
        "max_payload_bytes": 8,
        "max_send_msgs_per_s": 1250,
        "max_receive_msgs_per_s": 1250,
        "ordered": True,
        "lossy": True,
        "retains_state": False,
        "carries_identity": True,
        "carries_source": False,
        "carries_seq": False,
        "carries_present_at": False,
        "carries_gw": False,
        "clock_shared": False,
        "rate_limited": True,
        "replays_after_outage": frozenset(),
        "carried_kinds": frozenset({"state", "event", "command", "ack"}),
        "typical_latency_ms": 2,
        "max_hold_s": 0,
        "media_bytes_per_s": 0,
    }
    decl = LinkDeclaration(**given)
    for field in LINK_FIELDS:
        assert getattr(decl, field) == given[field], field
    assert decl.unknown_fields() == ()


def test_scen_link_declaration_defaults():
    """SCEN-LINK-DECLARATION-DEFAULTS.

    LinkDeclaration() with no argument: every field is None.
    """
    from composebus.transport_contract import LinkDeclaration

    decl = LinkDeclaration()
    for field in LINK_FIELDS:
        assert getattr(decl, field) is None, field


def test_scen_profile_link_default():
    """SCEN-PROFILE-LINK-DEFAULT.

    TransportProfile.bridge(FarSide.FULL_PEER) has link None and its three knobs
    as before. With link=LinkDeclaration(max_payload_bytes=8) it has that link and
    the same three knobs.
    """
    from composebus.transport_contract import (
        Directionality,
        FarSide,
        LinkDeclaration,
        QoS,
        TransportProfile,
    )

    plain = TransportProfile.bridge(FarSide.FULL_PEER)
    assert plain.link is None
    assert plain.qos is QoS.CRITICAL_ACK
    assert plain.directionality is Directionality.BIDIRECTIONAL
    assert plain.far_side is FarSide.FULL_PEER

    with_link = TransportProfile.bridge(
        FarSide.FULL_PEER, link=LinkDeclaration(max_payload_bytes=8))
    assert with_link.link == LinkDeclaration(max_payload_bytes=8)
    assert with_link.qos is plain.qos
    assert with_link.directionality is plain.directionality
    assert with_link.far_side is plain.far_side


def test_scen_carries_gw_declared(link_for):
    """SCEN-CARRIES-GW-DECLARED.

    The declarations of LINK-PEER-JSON, LINK-CAN-CLASSIC and LinkDeclaration()
    give carries_gw True, False and None, and unknown_fields() of the third names
    carries_gw.
    """
    from composebus.transport_contract import LinkDeclaration

    assert link_for("LINK-PEER-JSON").carries_gw is True
    assert link_for("LINK-CAN-CLASSIC").carries_gw is False
    bare = LinkDeclaration()
    assert bare.carries_gw is None
    assert "carries_gw" in bare.unknown_fields()


def test_scen_carries_identity_replaces_provenance(link_for):
    """SCEN-CARRIES-IDENTITY-REPLACES-PROVENANCE.

    carries_identity is True for LINK-PEER-JSON and None for LINK-UART. carries_source
    and carries_seq are True for the JSON link and None for the UART link. Neither
    object has an attribute `provenance`.
    """
    json_link = link_for("LINK-PEER-JSON")
    uart_link = link_for("LINK-UART")
    assert json_link.carries_identity is True
    assert uart_link.carries_identity is None
    assert json_link.carries_source is True and json_link.carries_seq is True
    assert uart_link.carries_source is None and uart_link.carries_seq is None
    assert not hasattr(json_link, "provenance")
    assert not hasattr(uart_link, "provenance")


class _ClockReceivingStub(Transport):
    """Hands each arrival to its bus, after the link's time relation is applied."""

    def __init__(self, link):
        super().__init__()
        self.link_decl = link
        self.present_at_degraded = 0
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
        from composebus.transport_contract import apply_link_time_relation

        msg, degraded = apply_link_time_relation(msg, self.link_decl)
        if degraded:
            self.present_at_degraded += 1
        for cb in list(self._callbacks):
            cb(msg)


def _clock_envelope(ns, **kw) -> BusMessage:
    from composebus.transport import BusMessage, MessageType

    base = dict(namespace=ns.throttle_left, type=MessageType.STATE, value=1,
                source="fx-node", timestamp=1765500000.123456, scope="global",
                sequence=1)
    base.update(kw)
    return BusMessage(**base)


def _clock_run(ns, clock_shared):
    """SCEN-CLOCK-SHARED-AT-A-RECEIVING-TRANSPORT's run for one clock_shared:
    the messages delivered on throttle/left, and the stub's present_at_degraded."""
    from composebus.bus import ComposeIOBus
    from composebus.transport_contract import LinkDeclaration

    bus = ComposeIOBus(bus_id=f"gw-clock-{clock_shared}", clock=lambda: 1000.0)
    stub = _ClockReceivingStub(LinkDeclaration(clock_shared=clock_shared))
    bus.attach_connector(stub, "global")
    delivered: list = []

    def _record(msg):
        if msg.namespace == ns.throttle_left:
            delivered.append(msg)

    bus.on_message(_record)
    bus.start(announce_time=False)
    try:
        stub.deliver(_clock_envelope(ns, present_at=1000.5))
        stub.deliver(_clock_envelope(ns))
    finally:
        bus.stop()
    return delivered, stub.present_at_degraded


def test_scen_clock_shared_at_a_receiving_transport(ns):
    """SCEN-CLOCK-SHARED-AT-A-RECEIVING-TRANSPORT.

    A test transport that delivers the envelopes it receives, built three times
    with a link declaring clock_shared True, False and None, each given two
    envelopes on throttle/left (one with present_at 1000.5, one without). Each
    transport delivers both to its bus. Asserted: with True the first message keeps
    present_at 1000.5 and present_at_degraded is 0; with False and with None the
    first arrives with no present_at and present_at_degraded is 1; the message that
    had no present_at is counted by none; TIME_RELATIONS reads ("shared",
    "independent"). [REQ-LINK-DECLARATION-CLOCK-SHARED]: the stub calls apply_link_time_relation on arrival.
    """
    from composebus.transport_contract import TIME_RELATIONS

    kept, degraded_true = _clock_run(ns, True)
    assert len(kept) == 2
    assert kept[0].present_at == 1000.5
    assert kept[1].present_at is None
    assert degraded_true == 0

    for clock_shared in (False, None):
        got, degraded = _clock_run(ns, clock_shared)
        assert len(got) == 2
        assert got[0].present_at is None
        assert got[1].present_at is None
        assert degraded == 1  # the first message only; the one without present_at is counted by none

    assert tuple(TIME_RELATIONS) == ("shared", "independent")


def test_scen_no_declaration_reads_as_unknown():
    """SCEN-NO-DECLARATION-READS-AS-UNKNOWN.

    A transport whose TransportProfile has link None, and one with no profile at
    all. link_declaration on each: all 18 fields named as unknown (17, and spec 108's
    media_bytes_per_s), and
    guarantees("ordered") is False.
    """
    from composebus.transport_contract import TransportProfile, link_declaration

    with_profile = _stub_with_profile(TransportProfile.bridge())
    no_profile = _stub_with_profile(None)

    for transport in (with_profile, no_profile):
        decl = link_declaration(transport)
        assert len(decl.unknown_fields()) == 18
        assert set(decl.unknown_fields()) == set(LINK_FIELDS)
        assert decl.guarantees("ordered") is False


def test_scen_unknown_not_guaranteed():
    """SCEN-UNKNOWN-NOT-GUARANTEED.

    lossy None, False and True: guarantees("lossy") is False, True and False. With
    replays_after_outage {"event"}: guarantees for "event" is True and for "state"
    is False. carries_gw and clock_shared are True on the declaration with both
    True, and False on the one with both None.
    """
    from composebus.transport_contract import LinkDeclaration

    assert LinkDeclaration(lossy=None).guarantees("lossy") is False
    assert LinkDeclaration(lossy=False).guarantees("lossy") is True
    assert LinkDeclaration(lossy=True).guarantees("lossy") is False

    replay = LinkDeclaration(replays_after_outage=frozenset({"event"}))
    assert replay.guarantees("replays_after_outage", "event") is True
    assert replay.guarantees("replays_after_outage", "state") is False

    both_true = LinkDeclaration(carries_gw=True, clock_shared=True)
    both_none = LinkDeclaration(carries_gw=None, clock_shared=None)
    assert both_true.guarantees("carries_gw") is True
    assert both_true.guarantees("clock_shared") is True
    assert both_none.guarantees("carries_gw") is False
    assert both_none.guarantees("clock_shared") is False


def test_scen_negative_rate_refused():
    """SCEN-NEGATIVE-RATE-REFUSED.

    LinkDeclaration(max_send_msgs_per_s=-1) raises ValueError naming the field.
    """
    from composebus.transport_contract import LinkDeclaration

    with pytest.raises(ValueError, match="max_send_msgs_per_s"):
        LinkDeclaration(max_send_msgs_per_s=-1)


def test_scen_non_bool_flag_refused():
    """SCEN-NON-BOOL-FLAG-REFUSED.

    LinkDeclaration(ordered="yes") raises ValueError naming the field.
    """
    from composebus.transport_contract import LinkDeclaration

    with pytest.raises(ValueError, match="ordered"):
        LinkDeclaration(ordered="yes")


def test_scen_numeric_field_nan_inf_bool_refused():
    """SCEN-NUMERIC-FIELD-NAN-INF-BOOL-REFUSED.

    A bool, NaN, infinity and an unknown kind each raise ValueError naming their
    field: max_payload_bytes=True, max_send_msgs_per_s=nan, max_hold_s=inf,
    carried_kinds={"video"}.
    """
    from composebus.transport_contract import LinkDeclaration

    cases = {
        "max_payload_bytes": {"max_payload_bytes": True},
        "max_send_msgs_per_s": {"max_send_msgs_per_s": float("nan")},
        "max_hold_s": {"max_hold_s": float("inf")},
        "carried_kinds": {"carried_kinds": frozenset({"video"})},
    }
    for field, kwargs in cases.items():
        with pytest.raises(ValueError, match=field):
            LinkDeclaration(**kwargs)


def test_scen_zero_payload_refused():
    """SCEN-ZERO-PAYLOAD-REFUSED.

    LinkDeclaration(max_payload_bytes=0) raises ValueError. With
    max_receive_msgs_per_s=0 it is built (a rate of 0 is allowed).
    """
    from composebus.transport_contract import LinkDeclaration

    with pytest.raises(ValueError):
        LinkDeclaration(max_payload_bytes=0)
    built = LinkDeclaration(max_receive_msgs_per_s=0)
    assert built.max_receive_msgs_per_s == 0


def test_scen_mqtt_declared_rate():
    """SCEN-MQTT-DECLARED-RATE.

    An MQTTTransport built with its defaults declares rate_limited False,
    max_send_msgs_per_s None and max_payload_bytes 268435455. One configured with
    max_send_msgs_per_s 200 and max_payload_bytes 131072 declares rate_limited
    False, 200 and 131072. One configured with max_payload_bytes 300000000 declares
    268435455, the MQTT protocol maximum.
    """
    default = MQTTTransport().profile.link
    assert default.rate_limited is False
    assert default.max_send_msgs_per_s is None
    assert default.max_payload_bytes == 268435455

    configured = MQTTTransport(max_send_msgs_per_s=200,
                               max_payload_bytes=131072).profile.link
    assert configured.rate_limited is False
    assert configured.max_send_msgs_per_s == 200
    assert configured.max_payload_bytes == 131072

    over = MQTTTransport(max_payload_bytes=300000000).profile.link
    assert over.max_payload_bytes == 268435455


def test_scen_uart_declared_rate():
    """SCEN-UART-DECLARED-RATE.

    A UARTTransport built with baud 115200, 8N1 framing and no max_payload_bytes
    (so L is 256), not connected, declares max_send_msgs_per_s 18:
    floor(0.4 * 115200 / (10 * 256)).
    """
    uart = UARTTransport(baud=115200)
    assert uart.profile.link.max_send_msgs_per_s == 18
