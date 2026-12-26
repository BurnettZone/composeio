"""What a refusal may show or log is decided by where its parts come from: the code, addresses
rendered by ``safe_url``, the class name of an underlying exception, a few fields of the standard
library's own exceptions and numbers the library measured. The text of a transport's exception,
of a server's header or of a list is never shown. Every planted secret starts with ``QZX``."""
from __future__ import annotations

import errno
import hashlib
import html
import logging
import os
import random
import socket
import traceback
import types

import pytest

from compose_plugins import plugin_list
from compose_plugins.errors import PluginContractRefusal
from compose_plugins.plugin_list import (
    Entry, FetchRefused, ListSource, ListUnreadable, SourcesRefused, TransportError,
)
from compose_plugins.web import make_app
from plist_helpers import (
    FakeNet, RawTLS, answer, artifact, entry, list_bytes, make_ca, source, transport_for,
)
from v02_helpers import wsgi
from wave2_helpers import make

SECRET = "QZX"
SIGNED = "https://lists.invalid/p.json?X-Amz-Signature=QZXsig"


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("parts-ca"))


@pytest.fixture(autouse=True)
def _every_level(caplog):
    caplog.set_level(logging.DEBUG)


def _said(exc: BaseException) -> "list[str]":
    """Every text of a refusal, the traceback a logger would print included."""
    assert exc.__context__ is None and exc.__cause__ is None and exc.__suppress_context__
    return [str(exc), repr(exc), repr(exc.args), str(getattr(exc, "part", "")),
            str(getattr(exc, "cause", "")), repr(getattr(exc, "reasons", "")),
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))]


def _clean(caplog, *texts) -> None:
    for text in (*texts, caplog.text, *(r.getMessage() for r in caplog.records)):
        assert SECRET not in text, text[:600]


def _raising(factory):
    def transport(url, **kw):
        raise factory()
    return transport


def _read(transport, address: str = SIGNED) -> ListUnreadable:
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("maker", address), transport=transport)
    return exc.value


def _everything(tmp_path, transport, address: str = SIGNED) -> "list[str]":
    """The refusal of a direct read, the index page and the state folder."""
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    texts = _said(_read(transport, address))
    app = make_app(pm, list_sources=(ListSource("maker", address),), list_transport=transport)
    status, _, page = wsgi(app, "", "/")
    assert status.startswith("200") and "pm-list-missing" in page
    texts.append(page)
    texts += [p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file()]
    return texts


def _fetch_409(tmp_path, transport) -> "list[str]":
    """The refusal of a fetch, its 409 page and the state folder."""
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    served = FakeNet({source().address: list_bytes(entry("0" * 64))})

    def both(url, **kw):
        return (served if url != artifact() else transport)(url, **kw)
    (row,) = pm.mark(plugin_list.ParsedList(source(), (entry("0" * 64),)))
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(row.entry, transport=both)
    app = make_app(pm, list_sources=(source(),), list_transport=both)
    wsgi(app, "", "/")
    status, _, page = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": "hello_world"})
    assert status.startswith("409"), status
    return _said(exc.value) + [page] + [p.read_text(errors="replace")
                                        for p in tmp_path.rglob("*") if p.is_file()]


# --------------------------------------------------------------------------- #
# R1: the release gate's vectors (round 6), and its fuzz
# --------------------------------------------------------------------------- #
_A = "https://a.invalid/x"
_MESSAGES = {
    "n01": '{"from":"%s","to":"https://QZXu:QZXp@b.invalid/y"}' % _A,
    "n02": '<a href="https://a.invalid/">https://QZXu:QZXp@b.invalid/</a>',
    "n03": f"mirrors {_A},https://QZXu:QZXp@b.invalid/y tried",
    "n03b": f"tried ['{_A}','https://QZXu:QZXp@b.invalid/y']",
    "n04": "GET /p.json?sig=ab)QZXq failed",
    "n05": "GET /p.json?sig=ab'QZXq failed",
    "n06": "GET /p.json?sig=ab<QZXq failed",
    "n06b": 'GET /p.json?sig=ab"QZXq failed',
    "n07": "GET https://h.invalid/p.json?sig=ab)QZXq failed",
    "n08": "GET https://a.invalid/x;u:QZXp@b.invalid failed",
    "n09": "GET /p?<query removed>&sig=QZXq failed",
    "n09b": "auth <user removed>u:QZXp@h.invalid failed",
    "n11": "GET https://u:QZXa\u00a0QZXb@h.invalid/x failed",
    "n12": "auth u:QZXp\uff20h.invalid failed",
    "n13": "see https://a.invalid/#https://QZXu:QZXp@b.invalid",
    "n14": "GET https://h.invalid/p?sig=QZXq).; failed",
    "n16": "q" * 150 + f' "{_A}","https://QZXu:QZXp@b.invalid/y"',
    "n17": "w" * 185 + " https://u:pa/ss@h.invalid/QZXp",
}
_FAULTS = {name: (lambda text=text: OSError(text)) for name, text in _MESSAGES.items()}
_FAULTS["n15"] = lambda: TransportError(
    "unreachable", f'["{_A}","https://QZXu:QZXp@b.invalid/y"]',
    cause=f'OSError: ["{_A}","https://QZXu:QZXp@b.invalid/y"]')


@pytest.mark.parametrize("name", sorted(_FAULTS))
def test_r1_a_transports_text_is_shown_nowhere(tmp_path, name, caplog):
    _clean(caplog, *_everything(tmp_path, _raising(_FAULTS[name])))


@pytest.mark.parametrize("message", [
    '{"from":"https://a.invalid/x","to":"https://QZXu:QZXp@b.invalid/y"}',
    "GET /dl?X-Amz-Signature=ab)QZXq failed",
], ids=["n18", "n19"])
def test_r1_a_transports_text_is_not_on_the_409_page(tmp_path, message, caplog):
    _clean(caplog, *_fetch_409(tmp_path, _raising(lambda: OSError(message))))


@pytest.mark.parametrize("location", [
    "https://127.0.0.1:9/x,https://QZXu:QZXp@127.0.0.1:9/y",
    "https://u:QZXa\u00a0QZXb@127.0.0.1:9/x",
], ids=["n20", "n21"])
def test_r1_r2_a_servers_redirect_is_shown_nowhere(ca, tmp_path, location, caplog):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: answer(
        s, 302, [("Location", location), ("Content-Length", "0")]))
    try:
        _clean(caplog, *_everything(tmp_path, transport_for(ca[0]), srv.url("/p.json")))
    finally:
        srv.close()


@pytest.mark.parametrize("style", [
    "https://styles.invalid/a.css?v=QZXok", "https:///QZXu:QZXp@styles.invalid/a.css",
    "https://QZXu%3AQZXp%40styles.invalid/a.css", "https://QZXu@styles.invalid/a.css",
    "https://QZXu:QZXp\uff20styles.invalid/a.css",
], ids=["n22", "n23", "n24", "n25", "n26"])
def test_r1_a_style_url_is_shown_only_as_the_operators_own_link(tmp_path, style, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    net = _raising(lambda: OSError("boom"))
    try:
        app = make_app(pm, style_url=style, list_sources=(source(),), list_transport=net)
    except PluginContractRefusal as exc:
        _clean(caplog, str(exc), repr(exc))
        return
    page = wsgi(app, "", "/")[2]
    link = f'<link rel="stylesheet" href="{html.escape(style)}">'
    assert link in page
    _clean(caplog, page.replace(link, ""))


def _glued_and_query_texts():
    """The gate's generators (seed 20261225): 20,000 glued URLs, 20,000 bare queries."""
    rnd = random.Random(20261225)
    seps = list(",;'\"<>|`{}^\\") + ["\",\"", "','", "\">"]
    pw_chars = "abc019()'\"!$*+,;=~-_."
    for _ in range(20000):
        sep = rnd.choice(seps)
        pw = "QZX" + "".join(rnd.choice(pw_chars) for _ in range(rnd.randint(0, 4))) + "QZX"
        second = f"https://u:{pw}@b.invalid/y"
        yield rnd.choice(["{}", "[{}]", "x {} y", "({})"]).format(f"https://a.invalid/x{sep}{second}")
    for _ in range(20000):
        v = "".join(rnd.choice("ab()'\"<>!*;,.:") for _ in range(rnd.randint(1, 4)))
        yield f"GET /p.json?sig=ab{v}QZXq&x=1 failed"


def test_r1_no_fuzzed_transport_text_reaches_a_refusal_or_the_log(caplog):
    cases = 0
    for text in _glued_and_query_texts():
        for fault in (OSError(text), TransportError("unreachable", text, cause=text)):
            got = _read(_raising(lambda: fault))
            for said in (str(got), repr(got), got.part, got.cause):
                assert SECRET not in said, (text, said)
        cases += 1
    assert cases == 40000 and SECRET not in caplog.text
    assert any(r.name == "compose_plugins.plugin_list" for r in caplog.records)


def test_r1_r2_no_fuzzed_address_is_shown_with_its_secret():
    for text in _glued_and_query_texts():
        if text.startswith("https://"):
            shown = plugin_list.safe_url(text)
            assert SECRET not in shown, (text, shown)


# --------------------------------------------------------------------------- #
# R1: a custom transport's exception gives its class name, and nothing is chained
# --------------------------------------------------------------------------- #
class MyTransportError(Exception):
    pass


class MyRefusal(TransportError):
    pass


@pytest.mark.parametrize(("fault", "shown"), [
    (lambda: MyTransportError("token QZXt"), "unreachable: MyTransportError"),
    (lambda: OSError(5, "QZXstrerror", "/QZX/file"), "unreachable: OSError"),
    (lambda: TransportError("unreachable", "QZXpart", cause="QZXcause"), "unreachable: TransportError"),
    (lambda: MyRefusal("http-status", "403 QZXpart"), "http-status: MyRefusal"),
    (lambda: TransportError("QZXcode", "QZXpart"), "unreachable: "),
    (lambda: ListUnreadable("not-json", "QZXpart", cause="QZXcause"), "unreachable: ListUnreadable"),
], ids=["own-class", "stdlib-class", "transport-error", "subclass", "bad-code", "a-refusal"])
def test_r1_a_custom_transports_exception_is_named_by_its_class(tmp_path, fault, shown, caplog):
    address = "https://lists.invalid/p.json"
    got = _read(_raising(fault), address)
    assert str(got).startswith(shown) and address in str(got), str(got)
    _clean(caplog, *_everything(tmp_path, _raising(fault), address))


def test_r1_a_logged_traceback_holds_no_chained_original(caplog):
    # the secret is built at run time: a traceback quotes this file's own source lines
    try:
        raise KeyError("the caller's own handler")
    except KeyError:
        try:
            plugin_list.read_list(ListSource("s", SIGNED),
                                  transport=_raising(lambda: MyTransportError(SECRET + "t")))
        except ListUnreadable as exc:
            logging.getLogger("host").exception("the list failed")
            assert exc.__suppress_context__ and exc.__cause__ is None
    assert "Traceback" in caplog.text and "MyTransportError (" in caplog.text
    _clean(caplog)


# --------------------------------------------------------------------------- #
# R1: the standard library's fields are shown (the control), and only they
# --------------------------------------------------------------------------- #
def test_r1_a_refused_connection_shows_errno_and_strerror():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = f"https://127.0.0.1:{listener.getsockname()[1]}/p.json"
    got = _read(plugin_list.https_transport(), address)
    assert got.cause == (f"ConnectionRefusedError: [Errno {errno.ECONNREFUSED}] "
                         f"{os.strerror(errno.ECONNREFUSED)}"), got.cause


def test_r1_a_bad_certificate_shows_library_reason_and_verify_message(ca):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: None)
    try:
        got = _read(transport_for(ca[0]), f"https://localhost:{srv.port}/p.json")
    finally:
        srv.close()
    assert got.cause.startswith("SSLCertVerificationError: [SSL: CERTIFICATE_VERIFY_FAILED] "
                                "Hostname mismatch"), got.cause


class _Homemade(OSError):
    pass


@pytest.mark.parametrize(("fault", "cause"), [
    (socket.gaierror(8, "no such name"), "gaierror: [Errno 8] no such name"),
    (OSError(5, "input/output error", "/QZX/one", None, "/QZX/two"),
     "OSError: [Errno 5] input/output error"),
    (OSError("QZXfree text"), "OSError"),
    (ValueError("QZXvalue"), "ValueError"),
    (_Homemade(5, "QZXstrerror"), "_Homemade"),
], ids=["gaierror", "no-filename", "no-errno", "value-error", "not-stdlib"])
def test_r1_only_the_listed_fields_of_an_exception_are_shown(monkeypatch, fault, cause, caplog):
    def resolve(*a, **kw):
        raise fault
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    got = _read(plugin_list.https_transport(), "https://lists.invalid/p.json")
    assert got.cause == cause, got.cause
    _clean(caplog, *_said(got))


@pytest.mark.parametrize(("head", "shown"), [
    (b"HTTP/1.1 403 QZXphrase\r\nContent-Length: 0\r\n\r\n", "403 from "),
    (b"HTTP/1.1 200 OK\r\nContent-Encoding: QZXenc\r\nContent-Length: 0\r\n\r\n",
     "a Content-Encoding other than identity from "),
], ids=["reason-phrase", "content-encoding"])
def test_r1_a_servers_own_words_are_not_shown(ca, head, shown, caplog):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: s.sendall(head))
    try:
        got = _read(transport_for(ca[0]), srv.url("/p.json"))
    finally:
        srv.close()
    assert got.code == "http-status" and got.part.startswith(shown), got.part
    _clean(caplog, *_said(got))


def test_r1_a_direct_call_of_the_default_transport_chains_nothing_printable(ca):
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: s.sendall(b"QZXstatus\r\n\r\n"))
    try:
        with pytest.raises(TransportError) as exc:
            transport_for(ca[0])(srv.url("/p.json"), sink=bytearray().extend, max_bytes=10,
                                 timeout_s=10, max_redirects=5)
    finally:
        srv.close()
    text = "".join(traceback.format_exception(type(exc.value), exc.value, exc.value.__traceback__))
    assert exc.value.cause == "BadStatusLine" and SECRET not in text, text


# --------------------------------------------------------------------------- #
# R1: a list's, a wheel's and a hand-made entry's own text is not quoted by a refusal
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("body", [
    b'{"list_version": 1, "plugins": [], "https://QZXu:QZXp@h": 1}',
    b'{"list_version": "QZXv", "plugins": []}',
    b'{"list_version": 1, "plugins": [{"QZXk": 1, "QZXk": 2}]}',
    b'{"list_version": 1, "plugins": [], "' + b"QZX" * 20 + b'": 1}',
], ids=["unknown-key", "version-text", "duplicate-key", "long-key"])
def test_r1_a_refused_lists_own_text_is_not_quoted(body, caplog):
    got = _read(FakeNet({SIGNED: body}))
    _clean(caplog, *[str(got), repr(got), got.part, got.cause,
                     "".join(traceback.format_exception(type(got), got, got.__traceback__))])


def test_r1_an_unknown_key_that_is_a_plain_word_is_named():
    body = b'{"list_version": 1, "plugins": [], "maintainer": 1, "not a word": 2}'
    assert _read(FakeNet({SIGNED: body})).part == 'unknown key "maintainer" and 1 other(s)'


def _hand_made(**changed) -> Entry:
    fields = dict(domain="hello_world", name="H", description="d",
                  repository="example-owner/example-plugins", version="1.0.0",
                  artifact_url=artifact(), sha256="0" * 64, contract="0.1", hosts=("testhost",),
                  requirements=())
    return Entry(**{**fields, **changed})


@pytest.mark.parametrize("changed", [
    {"contract": "QZXc"}, {"requires_python": "QZXr"}, {"platforms": ("QZXp",)},
    {"hosts": ("QZX host",)},
], ids=["contract", "python", "platform", "host"])
def test_r1_a_hand_made_entrys_text_is_not_in_a_refusal(tmp_path, changed, caplog):
    _, pm = make(tmp_path)
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(_hand_made(**changed), transport=FakeNet())
    assert exc.value.code == "not-runnable"
    _clean(caplog, str(exc.value), repr(exc.value), repr(exc.value.reasons))


@pytest.mark.parametrize("name", ["domain", "version", "contract"])
def test_r1_a_wheels_manifest_text_is_not_quoted(tmp_path, monkeypatch, name, caplog):
    data = {"domain": "hello_world", "version": "1.0.0", "contract": "0.1", name: "QZX manifest"}
    monkeypatch.setattr(plugin_list, "read_manifest", lambda p: types.SimpleNamespace(data=data))
    with pytest.raises(FetchRefused) as exc:
        plugin_list._check_wheel(_hand_made(), tmp_path / "x.whl")
    assert exc.value.code == "manifest-mismatch" and name in exc.value.part
    _clean(caplog, str(exc.value), repr(exc.value))


@pytest.mark.parametrize("sources", [
    (ListSource("https://u:QZXp@h/" + "x" * 40, "https://a.invalid/p"),),
    (ListSource("u:QZXp@h", "http://a.invalid/p"),),
    (ListSource("u:QZXp@h", "https://a.invalid/p"), ListSource("u:QZXp@h", "https://a.invalid/q")),
    (ListSource("QZX" * 20, "https://a.invalid/p"),),
], ids=["bad-name", "bad-address", "twice", "bad-plain-name"])
def test_r1_a_refused_set_of_sources_quotes_no_name(sources, caplog):
    with pytest.raises(SourcesRefused) as exc:
        plugin_list.check_sources(sources)
    assert "source " in exc.value.part, exc.value.part
    _clean(caplog, str(exc.value), repr(exc.value))


# --------------------------------------------------------------------------- #
# R2: an address safe_url cannot render cleanly is removed whole
# --------------------------------------------------------------------------- #
_LONG = ".".join(["h" * 60] * 4)                        # 243 characters


@pytest.mark.parametrize("address", [
    "https://u:QZXa QZXb@h.invalid/x", "https://h.invalid/a QZX", 'https://h.invalid/a"QZX',
    "https://h.invalid/a<QZX>", "https://h.invalid/a\\QZX", "https://h.invalid/\u00e9QZX",
    "https://QZX" + "h" * 300 + "/p", "https:///QZX", "QZX.invalid/p", "//QZX.invalid/p",
    "https://a.invalid/x,https://u:QZXp@b.invalid/y",
], ids=["spaces", "space", "quote", "angle", "backslash", "non-ascii", "long-host", "no-host",
        "no-scheme", "no-scheme-slashes", "url-with-a-user-part-inside"])
def test_r2_an_address_that_does_not_render_cleanly_is_removed(address):
    assert plugin_list.safe_url(address) == "<address removed>"


@pytest.mark.parametrize("address", [
    f"https://{_LONG}.example/p", "https://" + "h" * 253 + ":8443/p", "http://[2001:db8::9]:8/a%20b",
    "https://h.invalid/a/@scope/x;v=1,2", "/styles/a.css",
], ids=["long-but-allowed", "253", "ipv6", "path-punctuation", "site-path"])
def test_r2_a_clean_address_is_kept(address):
    assert plugin_list.safe_url(address) == address


def test_r2_a_300_character_host_is_nowhere(tmp_path, caplog):
    address = "https://QZX" + "h" * 300 + "/p.json"
    texts = _everything(tmp_path, _raising(lambda: MyTransportError("x")), address)
    assert "&lt;address removed&gt;" in next(t for t in texts if "pm-list-missing" in t)
    _clean(caplog, *texts)


def test_r2_an_entrys_address_with_spaces_is_removed_whole(tmp_path, caplog):
    _, pm = make(tmp_path)
    for url in ("https://u:QZXa QZXb QZXc@evil.invalid/x.whl",
                "https://u:QZXa\u00a0QZXb@evil.invalid/o/n/releases/download/v1/x.whl"):
        with pytest.raises(FetchRefused) as exc:
            pm.fetch(_hand_made(artifact_url=url), transport=FakeNet())
        assert exc.value.part.startswith('"<address removed>": '), exc.value.part
        _clean(caplog, *_said(exc.value))


# --------------------------------------------------------------------------- #
# R3: the second net, where the gate's mutants X3 and X5 survived
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", ["GET /p.json?a=1&sig=QZXq failed",
                                  "GET /dl?X-Amz-Date=1&X-Amz-Signature=QZXq"])
def test_r3_a_bare_query_is_removed_past_its_first_parameter(text):
    assert SECRET not in TransportError("unreachable", text).part


def test_r3_the_page_line_never_splits_a_marker():
    src = ListSource("m", "https://lists.invalid/p.json")
    seen = 0
    for k in range(40, 200):
        cause = "OSError: " + "a" * k + " https://u:p@h.invalid/x"
        exc = ListUnreadable("unreachable", src.address, cause=cause)
        line = plugin_list.page_text(exc, src)
        assert line.count("<") == line.count(">"), (k, line)
        seen += "<user removed>" in line
    assert seen


# --------------------------------------------------------------------------- #
# A part is shown as the value that was checked, never through the caller's object
# --------------------------------------------------------------------------- #
class _Posing(str):
    """A string whose own rendering is not its value."""

    def __format__(self, spec):
        return "QZXformat"

    def __str__(self):
        return "QZXstr"


class _EqualsAll:
    __hash__ = object.__hash__

    def __eq__(self, other):
        return True

    def __str__(self):
        return "QZXequals"


def test_a_plain_code_of_a_custom_transport_is_kept(caplog):
    got = _read(_raising(lambda: TransportError("timeout", "x")), "https://h.invalid/p")
    assert got.code == "timeout" and str(got) == "timeout: https://h.invalid/p"


@pytest.mark.parametrize("given, shown", [(_Posing("unreachable"), "unreachable"),
                                          (_Posing("timeout"), "timeout"),
                                          (_EqualsAll(), "unreachable")],
                         ids=["posing", "posing-timeout", "equals-all"])
def test_a_custom_transports_code_object_is_never_formatted(caplog, given, shown):
    src = ListSource("maker", "https://h.invalid/p")
    got = _read(_raising(lambda: TransportError(given, "x", cause="c")), src.address)
    assert type(got.code) is str and got.code == shown
    _clean(caplog, *_said(got), str(got.code), plugin_list.page_text(got, src))


@pytest.mark.parametrize("changed", [{"hosts": (_Posing("otherhost"),)},
                                     {"contract": _Posing("9.9")},
                                     {"platforms": (_Posing("windows"),)},
                                     {"platforms": (_Posing("plan9"),)}],
                         ids=["host", "contract", "platform", "other-platform"])
def test_an_entry_value_that_is_not_a_plain_string_is_not_shown(tmp_path, caplog, changed):
    _, pm = make(tmp_path)
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(_hand_made(**changed), transport=FakeNet())
    assert "(not shown)" in str(exc.value)
    _clean(caplog, *_said(exc.value))


@pytest.mark.parametrize("name, value", [("hosts", "qzxsecret"), ("hosts", None),
                                         ("platforms", "qzxsecret"), ("platforms", "amacosb")])
def test_hosts_or_platforms_that_are_no_tuple_are_a_bad_field(tmp_path, name, value):
    _, pm = make(tmp_path)
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(_hand_made(**{name: value}), transport=FakeNet())
    assert [r.code for r in exc.value.reasons] == ["bad-field"]
    assert exc.value.reasons[0].text.startswith(f"{name}: expected ")
    assert "q, z, x" not in str(exc.value) and "qzxsecret" not in str(exc.value)


def test_hosts_and_platforms_given_as_lists_are_still_read(tmp_path):
    _, pm = make(tmp_path)
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(_hand_made(hosts=["gnomon"], platforms=["plan9"]), transport=FakeNet())
    assert [r.code for r in exc.value.reasons] == ["platform", "host"]
    assert "written for gnomon;" in str(exc.value)


@pytest.mark.parametrize("changed, code", [
    ({"repository": _Posing("other/repo")}, "artifact-host"),
    ({"sha256": _Posing("0" * 64)}, "sha-mismatch"),
    ({"sha256": _Posing(hashlib.sha256(b"x").hexdigest())}, "not-a-wheel")],
    ids=["repository", "sha256", "staged-name"])
def test_an_entry_string_is_shown_and_used_as_its_value(tmp_path, caplog, changed, code):
    _, pm = make(tmp_path)
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(_hand_made(**changed), transport=FakeNet({artifact(): b"x"}))
    assert exc.value.code == code
    _clean(caplog, *_said(exc.value))


def test_a_source_name_and_address_are_shown_as_their_values(tmp_path, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    src = ListSource(_Posing("maker"), _Posing("https://h.invalid/p"))
    net = FakeNet({"https://h.invalid/p": OSError()})
    status, _, page = wsgi(make_app(pm, list_sources=(src,), list_transport=net), "", "/")
    assert status.startswith("200") and 'The list &quot;maker&quot;' in page
    _clean(caplog, page)


class _Slices(str):
    """An address whose slices and stripped form are not its value."""

    def __getitem__(self, key):
        return "QZXslice"

    def lstrip(self, chars=None):
        return "https://qzxstripped.invalid/p"


def test_an_address_is_read_as_its_value_in_the_refusal_and_the_log(caplog):
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("maker", _Slices("https://h.invalid/p")),
                              transport=_raising(OSError))
    assert str(exc.value) == "unreachable: OSError (https://h.invalid/p)"
    assert "from h.invalid: " in caplog.text and "qzx" not in caplog.text.lower()


# --------------------------------------------------------------------------- #
# Nothing stays chained, and the log's cause is cut like the refusal's
# --------------------------------------------------------------------------- #
def test_a_list_that_is_not_utf8_chains_nothing(caplog):
    raw = b'{"plugins": [], "k": "QZXlist\xff"}'
    got = _read(FakeNet({"https://h.invalid/p": raw}), "https://h.invalid/p")
    assert got.code == "not-json"
    _clean(caplog, *_said(got))


def test_a_failing_list_sources_callable_chains_nothing(tmp_path, caplog):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))

    def sources():
        raise RuntimeError("QZXcallable")
    app = make_app(pm, list_sources=sources)
    with pytest.raises(SourcesRefused) as exc:
        app._list.current()
    _clean(caplog, *_said(exc.value))


def test_the_log_cuts_a_custom_transports_class_name_like_the_cause(caplog):
    name = "A" * 300
    got = _read(_raising(type(name, (Exception,), {})), "https://h.invalid/p")
    assert got.cause == name[:200]
    logged = [r.getMessage() for r in caplog.records if r.name == plugin_list.__name__]
    assert logged == [f"plug-in list from h.invalid: unreachable: {name[:200]}"]


# --------------------------------------------------------------------------- #
# A page reason names the field, and quotes a value of the list only when it is a plain word
# --------------------------------------------------------------------------- #
_URL = "https://QZXu:QZXp@h.invalid/p.json?sig=QZXq"


@pytest.mark.parametrize("value", [_URL, "QZXsecret token", "QZX-token", "Q" + "ZX" * 30],
                         ids=["credential-url", "spaces", "hyphen", "41-and-more"])
def test_a_duplicated_value_that_is_no_plain_word_is_withheld(tmp_path, caplog, value):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    twice = (entry("0" * 64, domain=value), entry("0" * 64, domain=value))
    marked = pm.mark(plugin_list.ParsedList(source(), twice))
    app = make_app(pm, list_sources=(source(),),
                   list_transport=FakeNet({source().address: list_bytes(*twice)}))
    status, _, page = wsgi(app, "", "/")
    assert status.startswith("200") and page.count("pm-reason-duplicate") == 2
    _clean(caplog, page, repr(marked), *[p.read_text(errors="replace")
                                        for p in tmp_path.rglob("*") if p.is_file()])
    for row in marked:
        texts = [r.text for r in row.reasons if r.code == "duplicate"]
        assert texts == ["the domain (value withheld) is that of more than one entry"]


def test_a_duplicated_plain_word_is_still_named(tmp_path):
    _, pm = make(tmp_path)
    twice = (entry("0" * 64, domain="spec_review"), entry("0" * 64, domain="spec_review"))
    marked = pm.mark(plugin_list.ParsedList(source(), twice))
    assert [[r.text for r in row.reasons] for row in marked] == [
        ["spec_review is the domain of more than one entry"]] * 2


@pytest.mark.parametrize("key", [_URL, "QZXsecret token", "QZX-token", "Q" + "ZX" * 30],
                         ids=["credential-url", "spaces", "hyphen", "41-and-more"])
def test_an_unknown_key_of_an_entry_that_is_no_plain_word_is_withheld(tmp_path, caplog, key):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    item = entry("0" * 64, **{key: 1})
    marked = pm.mark(plugin_list.ParsedList(source(), (item,)))
    app = make_app(pm, list_sources=(source(),),
                   list_transport=FakeNet({source().address: list_bytes(item)}))
    status, _, page = wsgi(app, "", "/")
    assert status.startswith("200") and "pm-reason-unknown-field" in page
    _clean(caplog, page, repr(marked), *[p.read_text(errors="replace")
                                        for p in tmp_path.rglob("*") if p.is_file()])
    assert [(r.code, r.text) for r in marked[0].reasons] == [
        ("unknown-field", "a key (name withheld) is not a field of a list entry")]


def test_an_unknown_key_of_an_entry_that_is_a_plain_word_is_still_named(tmp_path):
    _, pm = make(tmp_path)
    (row,) = pm.mark(plugin_list.ParsedList(source(), (entry("0" * 64, rating=5),)))
    assert [r.text for r in row.reasons] == ['"rating" is not a field of a list entry']
