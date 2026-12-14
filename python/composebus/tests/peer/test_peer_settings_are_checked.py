"""What a hub and a link refuse: a scope that is no list of texts, a port that does not exist, a wrong token."""
from __future__ import annotations

import logging

import pytest

from composebus.bus import ComposeIOBus
from composebus.peer import PeerHub, PeerLink
from composebus.peer import hub as hub_module

from peer_wire import RawPeer


@pytest.fixture
def hub():
    """Starts a hub, with its own bus, with the settings given; all are stopped at the end."""
    buses = []

    def start(**settings):
        bus, made = ComposeIOBus(bus_id="hub"), PeerHub(**settings)
        bus.attach_connector(made)
        buses.append(bus)
        bus.start(announce_time=False)
        return made
    yield start
    for bus in buses:
        bus.stop()


def answer(hub, **hello) -> dict:
    """The hub's answer to a hello with these keys, sent by hand."""
    raw = RawPeer(hub.port, **hello)
    try:
        return raw.read()
    finally:
        raw.close()


def test_a_link_refuses_one_text_as_its_subscriptions():
    with pytest.raises(TypeError, match="subscriptions takes a sequence of namespace patterns, not a single string"):
        PeerLink("127.0.0.1", 1, "hub/*")


@pytest.mark.parametrize("patterns", [["hub/*", 5], [None], [""], b"hub/*"], ids=repr)
def test_a_link_refuses_subscriptions_that_are_no_texts(patterns):
    with pytest.raises(ValueError, match="subscriptions pattern must be a non-empty str"):
        PeerLink("127.0.0.1", 1, patterns)


def test_a_link_takes_a_list_a_tuple_or_none_of_them():
    for patterns in (["a/*", "b"], ("a/*", "b"), []):
        assert PeerLink("127.0.0.1", 1, patterns).mirror.subscriptions() == list(patterns)


@pytest.mark.parametrize("subs", ["hub/*", ["hub/*", 5], [["hub/*"]], {"hub/*": 1}, None, 5], ids=repr)
def test_a_hub_refuses_a_scope_that_is_no_list_of_texts(hub, caplog, subs):
    caplog.set_level(logging.WARNING)
    made = hub()
    refusal = answer(made, subs=subs)
    assert (refusal["ch"], refusal["reason"]) == ("hello_reject", "bad-subs")
    assert made.session_count == 0 and not made.has_session("raw")
    assert made._peers == {}                       # it is no known edge, so nothing is held for it
    assert len([r for r in caplog.records if "subs" in r.getMessage()]) == 1


@pytest.mark.parametrize("hello", [{"subs": ["a/*"]}, {"subs": []}, {}], ids=repr)
def test_a_hub_takes_a_list_of_texts_and_reads_no_scope_as_an_empty_one(hub, hello):
    assert answer(hub(), **hello)["ch"] == "hello_ok"


@pytest.mark.parametrize("port", [-1, 65536, 70000, "8080", 80.0, True, None], ids=repr)
def test_a_hub_refuses_a_port_that_does_not_exist(port):
    with pytest.raises(ValueError, match="port must be an int from 0 to 65535"):
        PeerHub(port=port)


def test_a_hub_takes_the_first_and_the_last_port():
    assert [PeerHub(port=p).port for p in (0, 65535)] == [0, 65535]


@pytest.mark.parametrize("token", ["", "right ", "wrong", "rïght", "\ud800", 5, None, ["right"]], ids=ascii)
def test_a_wrong_token_is_refused_whatever_it_is(hub, token):
    made = hub(auth_token="right")
    refusal = answer(made, token=token, subs=[])
    assert (refusal["ch"], refusal["reason"]) == ("hello_reject", "auth")
    assert made.session_failures == 0


@pytest.mark.parametrize("token", ["right", "kľúč-鍵", 1234], ids=ascii)
def test_the_right_token_is_taken_and_compared_in_constant_time(hub, monkeypatch, token):
    compared, real = [], hub_module.hmac.compare_digest
    monkeypatch.setattr(hub_module.hmac, "compare_digest", lambda a, b: compared.append((a, b)) or real(a, b))
    assert answer(hub(auth_token=token), token=token, subs=[])["ch"] == "hello_ok"
    assert len(compared) == 1


def test_a_hub_without_a_token_asks_for_none(hub):
    assert answer(hub(), token="anything", subs=[])["ch"] == "hello_ok"
