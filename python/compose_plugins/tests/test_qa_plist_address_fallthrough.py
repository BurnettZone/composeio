import socket, pytest
from test_qa_plist_transport_limits import Srv, close_servers, ctx, pki, head, send  # noqa
from test_qa_plist_addresses_and_cut_body import call, good, prompt_server, REAL


def refused():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return good(p)


def test_third_address_reached(monkeypatch, pki, ctx):
    s = prompt_server(pki)
    table = [refused(), refused(), refused(), good(s.port)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k: table if h == "127.0.0.1" else REAL(h, p, *a, **k))
    assert call(s.url(), ctx)[0] == "ok"


def test_non_refused_error_falls_through(monkeypatch, pki, ctx):
    """e.g. an unroutable first address (ENETUNREACH / EHOSTUNREACH), not a refusal."""
    s = prompt_server(pki)
    nowhere = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("255.255.255.255", 443))
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k: [nowhere, good(s.port)] if h == "127.0.0.1" else REAL(h, p, *a, **k))
    assert call(s.url(), ctx)[0] == "ok"
