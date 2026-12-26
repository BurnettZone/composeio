"""No credential or signed query is ever shown or logged: not in a refusal's ``str()``, ``part``
or ``cause``, not on a page and not in a log record. Every test plants ``S3CRET`` in a URL's
user part, query or fragment and looks for it in everything captured."""
from __future__ import annotations

import html
import logging
import re

import pytest

from compose_plugins import plugin_list
from compose_plugins.errors import PluginContractRefusal
from compose_plugins.plugin_list import (
    Entry, FetchRefused, ListSource, ListUnreadable, SourcesRefused, TransportError,
)
from compose_plugins.web import make_app
from plist_helpers import (
    FakeNet, RawTLS, TLSServer, answer, artifact, entry, list_bytes, make_ca, source, transport_for,
)
from v02_helpers import wsgi
from wave2_helpers import make

SECRET = "S3CRET"
SIGNED = f"X-Amz-Signature={SECRET}"


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("redact-ca"))


@pytest.fixture(autouse=True)
def _every_level(caplog):
    caplog.set_level(logging.DEBUG)


def _clean(caplog, *texts) -> None:
    for text in (*texts, caplog.text, *(r.getMessage() for r in caplog.records)):
        assert SECRET not in text, text


#: an exception whose class name alone is longer than the page line
_LongName = type("E" * 300, (Exception,), {})


def _said(exc) -> tuple:
    return str(exc), exc.part, getattr(exc, "cause", "")


def _refusal(address, transport=None) -> ListUnreadable:
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("s", address), transport=transport or FakeNet())
    return exc.value


def _missing_line(page: str) -> str:
    (line,) = re.findall(r'class="pm-list-missing">([^<]*)<', page)
    return html.unescape(line)


@pytest.mark.parametrize("address", [
    f"https://user:{SECRET}@lists.invalid/p.json",
    f"https://user:{SECRET} and more@lists.invalid/p.json",
    f"https://user:{SECRET}?tail@lists.invalid/p.json",
    f"https://user:{SECRET}/tail@lists.invalid/p.json",
    f"https://user:{SECRET}#tail@lists.invalid/p.json",
    f"https:/user:{SECRET}@lists.invalid/p.json",
    f"https:////user:{SECRET}@lists.invalid/p.json",
    f"user:{SECRET}@lists.invalid/p.json",
    f"https://{SECRET}@lists.invalid/" + "x" * 80,
    f"http://lists.invalid/p.json?{SIGNED}",
    f"http://lists.invalid/p.json#{SECRET}",
    f"https://lists.invalid/p.json ?{SIGNED}",
    f"https://user:{SECRET}@[lists.invalid/p.json",
    f"https://user:{SECRET}@lists.invalid/p.json".encode(),
], ids=["user", "space", "question-mark", "slash", "hash", "one-slash", "four-slashes",
        "no-scheme", "cut-after-60", "query", "fragment", "space-before-query", "bracket", "bytes"])
def test_a_direct_read_of_a_refused_address_echoes_no_secret(address, caplog):
    got = _refusal(address)
    assert got.code == "not-https" and "removed>" in got.part or isinstance(address, bytes)
    _clean(caplog, *_said(got))


@pytest.mark.parametrize("fault", [
    lambda url: TransportError("http-status", f"403 from {url}"),
    lambda url: TransportError("unreachable", url, cause=f"OSError: cannot open {url}"),
    lambda url: OSError(f"cannot open {url}"),
    lambda url: OSError(f"cannot open '/p.json?{SIGNED}'"),
    lambda url: OSError(f"proxy https://user:{SECRET}@proxy.invalid refused"),
    lambda url: OSError("x" * 480 + f" https://user:{SECRET}" + "y" * 40 + "@proxy.invalid"),
], ids=["status", "transport-cause", "any-exception", "relative", "user-part", "long"])
def test_a_failed_read_of_a_signed_address_echoes_no_secret(fault, caplog):
    address = f"https://lists.invalid/p.json?{SIGNED}#{SECRET}"
    got = _refusal(address, FakeNet({address: fault(address)}))
    _clean(caplog, *_said(got))


@pytest.mark.parametrize(("status", "location"), [
    (302, f"https://user:{SECRET}@127.0.0.1:9/p.json"),
    (302, f"http://127.0.0.1:9/p.json?{SIGNED}"),
    (302, f"/again?{SIGNED}"),
], ids=["user-part", "to-http", "redirect-limit"])
def test_a_servers_redirect_echoes_no_secret(ca, status, location, caplog):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: answer(
        s, status, [("Location", location), ("Content-Length", "0")]))
    try:
        got = _refusal(srv.url("/p.json"), transport_for(ca[0]))
    finally:
        srv.close()
    assert got.code in ("not-https", "redirect-limit") and "removed>" in got.part, got.part
    _clean(caplog, *_said(got))


def _signed_download(ca, plan):
    """A transport that runs the real https transport against a local server, whose download
    link redirects to a signed address answered by ``plan``."""
    srv = TLSServer(ca[1], ca[2])
    srv.plan["/dl"] = ("redirect", 302, f"/signed?{SIGNED}")
    srv.plan[f"/signed?{SIGNED}"] = plan
    real = transport_for(ca[0])

    def transport(url, **kw):
        if url != artifact():
            return FakeNet({source().address: list_bytes(entry("0" * 64))})(url, **kw)
        return real(srv.url("/dl"), **kw)
    return srv, transport


@pytest.mark.parametrize("plan", [("status", 403), ("body", b"ab", 9)],
                         ids=["refused", "cut-body"])
def test_a_refused_signed_download_echoes_no_secret_in_the_error_or_the_page(ca, tmp_path, plan,
                                                                              caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    srv, transport = _signed_download(ca, plan)
    try:
        (row,) = pm.mark(plugin_list.ParsedList(source(), (entry("0" * 64),)))
        with pytest.raises(FetchRefused) as exc:
            pm.fetch(row.entry, transport=transport)
        app = make_app(pm, list_sources=(source(),), list_transport=transport)
        wsgi(app, "", "/")
        status, _, page = wsgi(app, "", "/list/fetch", "POST",
                               {"source": "maker", "domain": "hello_world"})
    finally:
        srv.close()
    assert any(path == f"/signed?{SIGNED}" for path, _ in srv.requests)     # the link was asked
    assert status.startswith("409") and "/signed?&lt;query removed&gt;" in page, page
    _clean(caplog, page, *_said(exc.value))


def test_the_page_line_shows_code_cause_and_host_and_no_secret(tmp_path, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    host = "a-rather-long-host-name.lists.example.invalid"
    address = f"https://{host}/a/long/path/to/the/list/of/plug-ins/plugins.json?{SIGNED}"
    app = make_app(pm, list_sources=(ListSource("m" * 40, address),),
                   list_transport=FakeNet({address: _LongName(f"cannot open {address}")}))
    page = wsgi(app, "", "/")[2]
    line = _missing_line(page)
    assert line.startswith(f'The list "{"m" * 40}" could not be read: unreachable: EEEE')
    assert line.endswith(f"... ({host})") and len(line) <= 200, line
    (record,) = [r for r in caplog.records if r.name == "compose_plugins.plugin_list"]
    assert "E" * 150 in record.getMessage()                             # the log keeps the cause
    _clean(caplog, page)


def test_the_page_line_names_the_host_the_redirect_led_to(ca, tmp_path, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: answer(
        s, 302, [("Location", f"https://localhost:9/p?{SIGNED}"), ("Content-Length", "0")]))
    try:
        app = make_app(pm, list_sources=(ListSource("maker", srv.url(f"/p.json?{SIGNED}")),),
                       list_transport=transport_for(ca[0]))
        page = wsgi(app, "", "/")[2]
    finally:
        srv.close()
    line = _missing_line(page)
    assert "unreachable: ConnectionRefusedError: " in line and line.endswith("(localhost)"), line
    _clean(caplog, page)


def test_a_refused_artifact_address_echoes_no_secret(tmp_path, caplog):
    _, pm = make(tmp_path)
    url = f"https://user:{SECRET}@github.invalid/x.whl?{SIGNED}"
    hand_made = Entry("hello_world", "H", "d", "example-owner/example-plugins", "1.0.0", url,
                      "0" * 64, "0.1", ("testhost",), ())
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(hand_made, transport=FakeNet())
    assert exc.value.code == "artifact-host" and "removed>" in exc.value.part
    _clean(caplog, *_said(exc.value))


@pytest.mark.parametrize("sources", [
    (ListSource(f"https://user:{SECRET}@lists.invalid/" + "x" * 60, "https://a.invalid/p"),),
    (("maker", f"https://user:{SECRET}@lists.invalid/p"),),
], ids=["address-as-name", "not-a-source"])
def test_a_refused_set_of_sources_echoes_no_secret(tmp_path, sources, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    with pytest.raises(SourcesRefused) as direct:
        plugin_list.check_sources(sources)
    with pytest.raises(PluginContractRefusal) as made:
        make_app(pm, list_sources=sources)
    page = wsgi(make_app(pm, list_sources=lambda: sources), "", "/")[2]
    assert "pm-list-missing" in page
    _clean(caplog, str(direct.value), direct.value.part, str(made.value), page)


def test_a_refused_style_url_echoes_no_secret(tmp_path, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    with pytest.raises(PluginContractRefusal) as exc:
        make_app(pm, style_url=f"http://user:{SECRET}@styles.invalid/a.css?{SIGNED}")
    assert "styles.invalid/a.css" in str(exc.value)
    _clean(caplog, str(exc.value))


@pytest.mark.parametrize(("url", "safe"), [
    ("https://h.invalid:8443/a/@scope/list.json", "https://h.invalid:8443/a/@scope/list.json"),
    ("https://u:p@h.invalid:8443/a?b=c#d",
     "https://<user removed>h.invalid:8443/a?<query removed>#<fragment removed>"),
    ("https://[::1]:8/a?b", "https://[::1]:8/a?<query removed>"),
    ("/styles/a.css?v=1", "/styles/a.css?<query removed>"),
    ("https://u:pa/ss@h.invalid/a", "<address removed>"),
    (None, "<NoneType, not an address>"),
], ids=["plain", "all-parts", "ipv6", "relative", "unreadable", "not-a-text"])
def test_safe_url_keeps_scheme_host_port_and_path(url, safe):
    assert plugin_list.safe_url(url) == safe
    assert plugin_list.safe_url(safe) == safe or url is None


def test_redacting_twice_changes_nothing():
    address = "https://u:p@h.invalid/a/pkg@1.0?b=c#d"
    once = TransportError("unreachable", address, cause=f"OSError: {address}")
    again = ListUnreadable(once.code, once.part, cause=once.cause)
    assert (again.part, again.cause) == (once.part, once.cause)
    assert once.part == "https://<user removed>h.invalid/a/pkg@1.0?<query removed>#<fragment removed>"


# --------------------------------------------------------------------------- #
# The order of cleaning and cutting, the rule for a user part without a scheme,
# and the two refusals that name an address no request was made to
# --------------------------------------------------------------------------- #
def test_a_user_part_that_straddles_the_cut_is_removed(caplog):
    cause = "a" * 172 + f" u:{SECRET}" + "b" * 30 + "@h.invalid"      # the '@' is past character 200
    got = TransportError("unreachable", source().address, cause=cause)     # the second net
    assert len(got.cause) <= 200
    _clean(caplog, *_said(got))


@pytest.mark.parametrize("password", [
    SECRET, f"{SECRET}(tail", f"{SECRET}/tail", f"{SECRET}'tail", f'{SECRET}"tail', f"{SECRET}://tail",
], ids=["plain", "paren", "slash", "single-quote", "double-quote", "scheme-like"])
@pytest.mark.parametrize("around", ["auth u:{}@h.invalid failed", "connect to 'u:{}@h.invalid:443' failed"],
                         ids=["bare", "quoted"])
def test_a_user_part_without_a_scheme_is_removed_whole(password, around, caplog):
    got = TransportError("unreachable", source().address, cause=around.format(password))
    assert "<user removed>h.invalid" in got.cause and "u:" not in got.cause, got.cause
    _clean(caplog, *_said(got))


@pytest.mark.parametrize("text", [
    "(https://h.invalid/a/pkg@1.0) failed", "'https://h.invalid/@scope/list' failed",
    "<https://h.invalid/a/pkg@1.0>", "url=https://h.invalid/a/pkg@1.0",
])
def test_an_at_sign_in_the_path_of_a_url_is_kept(text):
    assert TransportError("unreachable", text).part == text


@pytest.mark.parametrize("location", [f"javascript:alert('{SECRET}')", f"data:text/plain,{SECRET}"],
                         ids=["javascript", "data"])
def test_a_redirect_to_another_scheme_is_named_only_as_removed(ca, location, caplog):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: answer(
        s, 302, [("Location", location), ("Content-Length", "0")]))
    try:
        got = _refusal(srv.url("/p.json"), transport_for(ca[0]))
    finally:
        srv.close()
    assert got.code == "not-https" and got.part == "<address removed>", got.part
    _clean(caplog, *_said(got))


def test_a_direct_read_removes_an_address_with_spaces_whole(caplog):
    got = _refusal(f"https://u:one {SECRET} three@h.invalid/x")
    assert got.part == '"<address removed>"'
    _clean(caplog, *_said(got))


# --------------------------------------------------------------------------- #
# The style sheet's address is the operator's own link: no user part, a query as given
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("url", [
    f"https://user:{SECRET}@styles.invalid/a.css", f"https://{SECRET}@styles.invalid/a.css?v=1",
    f"https:////user:{SECRET}@styles.invalid/a.css",
], ids=["user-and-password", "user-only", "extra-slashes"])
def test_a_style_url_with_a_user_part_is_refused(tmp_path, url, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    with pytest.raises(PluginContractRefusal) as exc:
        make_app(pm, style_url=url)
    assert "style_url REFUSED" in str(exc.value)
    _clean(caplog, str(exc.value))


@pytest.mark.parametrize("url", [
    "https://styles.invalid/a.css?v=2&sig=abc", "/static/a.css?v=2", "https://styles.invalid/@scope/a.css",
], ids=["query", "relative-query", "at-in-path"])
def test_a_style_url_is_linked_as_given(tmp_path, url):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    page = wsgi(make_app(pm, style_url=url), "", "/")[2]
    assert f'<link rel="stylesheet" href="{html.escape(url)}">' in page


# --------------------------------------------------------------------------- #
# The page line keeps the host whole
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("labels", [0, 2], ids=["short-host", "143-characters"])
def test_the_page_line_never_cuts_the_host(tmp_path, labels, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    host = ("h" * 60 + ".") * labels + "lists.example.invalid"
    address = f"https://{host}/p.json"
    app = make_app(pm, list_sources=(ListSource("m" * 40, address),),
                   list_transport=FakeNet({address: _LongName()}))
    line = _missing_line(wsgi(app, "", "/")[2])
    assert line.endswith(f"... ({host})"), line
    assert labels or len(line) == 200, line


# --------------------------------------------------------------------------- #
# The punctuation after a URL stays, and a cut never splits a marker
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(("text", "safe"), [
    (f"get 'https://h.invalid/x?s={SECRET}': refused", "get 'https://h.invalid/x?<query removed>': refused"),
    (f'"https://h.invalid/x#{SECRET}", then', '"https://h.invalid/x#<fragment removed>", then'),
    (f"<https://h.invalid/x?s={SECRET}>", "<https://h.invalid/x?<query removed>>"),
    (f"(https://h.invalid:8443?s={SECRET}).", "(https://h.invalid:8443?<query removed>)."),
    (f"get /p.json?s={SECRET}: refused", "get /p.json?<query removed>: refused"),
    ('"https://h.invalid/x": refused', '"https://h.invalid/x": refused'),
    ("https://[::1]", "https://[::1]"),
], ids=["quote-colon", "quote-comma", "angle", "paren-stop", "bare-query", "no-query", "ipv6"])
def test_the_punctuation_after_a_redacted_url_stays(text, safe):
    once = TransportError("unreachable", text)
    assert once.part == safe
    assert TransportError("unreachable", once.part).part == safe


def test_a_refused_http_address_keeps_its_closing_quote():
    got = _refusal(f"http://lists.invalid/p.json?{SIGNED}")
    assert got.part == '"http://lists.invalid/p.json?<query removed>"'


def test_a_refused_artifact_address_keeps_its_closing_quote_and_colon(tmp_path):
    _, pm = make(tmp_path)
    hand_made = Entry("hello_world", "H", "d", "example-owner/example-plugins", "1.0.0",
                      f"https://[2001:db8::9]/x.whl?{SIGNED}", "0" * 64, "0.1", ("testhost",), ())
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(hand_made, transport=FakeNet())
    assert exc.value.part.startswith('"https://[2001:db8::9]/x.whl?<query removed>": '), exc.value.part


def test_a_cut_never_splits_a_marker():
    text = f"at https://u:{SECRET}@h.invalid/a?s=1#f and {SECRET}@h.invalid then /p?s=1 end"
    whole = plugin_list._clean(text)
    markers = ("<user removed>", "?<query removed>", "#<fragment removed>")
    assert all(marker in whole for marker in markers)
    for limit in range(1, len(whole) + 1):
        cut = plugin_list._clean(text, limit)
        rest = cut
        for marker in markers:
            rest = rest.replace(marker, "")
        assert whole.startswith(cut) and len(cut) <= limit, (limit, cut)
        assert "removed" not in rest and not rest.endswith(("<", "?<", "#<")), (limit, cut)
        assert "<user" not in rest and "<query" not in rest and "<frag" not in rest, (limit, cut)


def test_a_long_refused_address_has_no_part_of_a_marker(caplog):
    got = _refusal(f"https://user:{SECRET}@[2001:db8::1]:8443/p.json?sig={SECRET}")
    assert not re.search(r"remo(?!ved>)|<query(?! removed>)", got.part), got.part
    _clean(caplog, *_said(got))


@pytest.mark.parametrize("path", ["/o/n/releases/download/v1/x.whl", "/o/" + "n" * 300],
                         ids=["past-60-characters", "past-the-limit"])
def test_a_long_artifact_address_is_quoted_and_closed(tmp_path, path, caplog):
    _, pm = make(tmp_path)
    hand_made = Entry("hello_world", "H", "d", "example-owner/example-plugins", "1.0.0",
                      f"https://[2001:db8::9]{path}?{SIGNED}", "0" * 64, "0.1", ("testhost",), ())
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(hand_made, transport=FakeNet())
    shown = f"https://[2001:db8::9]{path}?<query removed>" if len(path) < 100 else None
    head = f'"{shown}": expected ' if shown else '"https://[2001:db8::9]/o/nnn'
    assert exc.value.part.startswith(head) and '": expected ' in exc.value.part, exc.value.part
    _clean(caplog, *_said(exc.value))
