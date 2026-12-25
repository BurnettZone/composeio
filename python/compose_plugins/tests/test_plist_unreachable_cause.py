"""An ``unreachable`` outcome of the plug-in list says why: the error object's ``cause`` names
the exception (its class, and the listed fields of the standard library's own), and the page and
the log show it. It never holds a transport's own message, a URL's user part or query, or bytes
the server sent."""
from __future__ import annotations

import html
import logging
import re
import socket

import pytest

from compose_plugins import plugin_list
from compose_plugins.plugin_list import FetchRefused, ListSource, ListUnreadable, TransportError
from compose_plugins.web import make_app
from plist_helpers import (
    FakeNet, RawTLS, artifact, entry, make_ca, source, transport_for,
)
from v02_helpers import wsgi
from wave2_helpers import make

LOG = "compose_plugins.plugin_list"


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("cause-ca"))


def _read(address: str, transport) -> ListUnreadable:
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("s", address), transport=transport)
    return exc.value


def _logged(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name == LOG)


def test_a_refused_connection_names_its_class(caplog):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = f"https://127.0.0.1:{listener.getsockname()[1]}/p.json"
    got = _read(address, plugin_list.https_transport())     # closed again: the connect is refused
    assert got.code == "unreachable" and got.part == address
    assert got.cause.startswith("ConnectionRefusedError: "), got.cause
    assert str(got) == f"unreachable: {got.cause} ({address})"
    assert got.cause in _logged(caplog) and "127.0.0.1" in _logged(caplog)


def test_the_page_and_the_log_show_the_cause(ca, tmp_path, caplog):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: None)
    try:
        _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
        address = f"https://localhost:{srv.port}/p.json"      # the certificate is for 127.0.0.1
        app = make_app(pm, list_sources=(ListSource("maker", address),),
                       list_transport=transport_for(ca[0]))
        page = wsgi(app, "", "/")[2]
    finally:
        srv.close()
    (line,) = re.findall(r'class="pm-list-missing">([^<]*)<', page)
    assert html.unescape(line).startswith(
        'The list "maker" could not be read: unreachable: SSLCertVerificationError: ')
    assert "Hostname mismatch" in line and len(html.unescape(line)) <= 200
    (record,) = [r for r in caplog.records if r.name == LOG]
    assert record.levelno == logging.WARNING and "Hostname mismatch" in record.getMessage()


def test_a_refused_fetch_carries_the_cause(tmp_path, caplog):
    _, pm = make(tmp_path)
    (row,) = pm.mark(plugin_list.ParsedList(source(), (entry("0" * 64),)))
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(row.entry, transport=FakeNet({artifact(): OSError("the wire is cut")}))
    assert exc.value.code == "unreachable" and exc.value.cause == "OSError"
    assert "unreachable: OSError (" in str(exc.value) and "fetch" in _logged(caplog)
    assert "wire" not in str(exc.value) + _logged(caplog)


_SECRET_TEXT = "proxy https://someone:pa55word@proxy.invalid:8080/x?token=t0ken99 refused"


@pytest.mark.parametrize("fault", [
    lambda: OSError(_SECRET_TEXT),
    lambda: TransportError("unreachable", "a.invalid", cause=_SECRET_TEXT),
], ids=["any-exception", "transport-error"])
def test_no_credential_or_query_in_the_cause_or_the_log(fault, caplog):
    address = "https://lists.invalid/p.json?key=qu3ry77"
    got = _read(address, FakeNet({address: fault()}))
    assert got.cause in ("OSError", "TransportError"), got.cause
    net = TransportError("unreachable", "a.invalid", cause=_SECRET_TEXT)          # the second net
    assert "proxy.invalid:8080/x" in net.cause, net.cause       # the rest of the message stays
    assert not any(secret in net.cause for secret in ("pa55word", "someone", "t0ken99"))
    for secret in ("pa55word", "someone", "t0ken99"):
        assert secret not in got.cause and secret not in str(got)
    for secret in ("pa55word", "someone", "t0ken99", "qu3ry77"):
        assert _logged(caplog) and secret not in _logged(caplog)


def test_the_servers_own_bytes_are_never_quoted(ca, caplog):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: s.sendall(b"b0dy-of-the-answer\r\n\r\n"))
    try:
        got = _read(srv.url("/p.json"), transport_for(ca[0]))
    finally:
        srv.close()
    assert got.code == "unreachable" and got.cause == "BadStatusLine", got.cause
    assert "b0dy" not in str(got) and "b0dy" not in _logged(caplog)


@pytest.mark.parametrize("where", ["address", "redirect"])
def test_a_user_part_is_refused_before_any_connection_and_has_no_cause(ca, where, caplog):
    bad = "https://someone:pa55word@127.0.0.1:9/p.json"
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: s.sendall(
        f"HTTP/1.1 302 X\r\nLocation: {bad}\r\nContent-Length: 0\r\n\r\n".encode()))
    try:
        got = _read(bad if where == "address" else srv.url("/p.json"), transport_for(ca[0]))
    finally:
        srv.close()
    assert got.code == "not-https" and got.cause == "" and _logged(caplog) == ""
    assert srv.accepts == (0 if where == "address" else 1)
