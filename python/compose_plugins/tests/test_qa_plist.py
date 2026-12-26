"""Independent checks of the plug-in list, written from its spec rather than from the
implementation's own tests. Infrastructure reused: make_ca (openssl CA), and the 0.6.0 helpers
make/install/fixture_copy/wheel_of/wsgi.

Each security check has a negative control beside it (the same path without the fault is accepted).
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from compose_plugins import plugin_list, web
from compose_plugins.plugin_list import (
    Entry, FetchRefused, ListSource, ListUnreadable, ParsedList, TransportError,
)
from plist_helpers import PlainListener, RawTLS, answer, make_ca, ok
from v02_helpers import wheel_of, wsgi
from wave2_helpers import fixture_copy, install, make

REPO = "qa-owner/qa-plugins"
D = "hello_world"
TOKENS = ("ghp_QAQAQAtokenvalue111", "gho_QAQAQAtokenvalue222", "qa-netrc-secret", "qa-proxy-secret")


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("qa-ca"))


def ctx_for(ca):
    return ssl.create_default_context(cafile=str(ca[0]))


def T(ca):
    return plugin_list.https_transport(ssl_context=ctx_for(ca))


def call(t, url, max_bytes=10_000, timeout_s=10.0, max_redirects=5):
    got = bytearray()
    final = t(url, sink=got.extend, max_bytes=max_bytes, timeout_s=timeout_s, max_redirects=max_redirects)
    return final, bytes(got)


# --------------------------------------------------------------------------- #
# entries
# --------------------------------------------------------------------------- #
def art(repo=REPO, tag="v1", file="hello_world-1.0.0-py3-none-any.whl"):
    return f"https://github.com/{repo}/releases/download/{tag}/{file}"


def item(sha, **over):
    d = {"domain": D, "name": "Hello", "description": "Greets.", "repository": REPO, "version": "1.0.0",
         "artifact_url": art(), "sha256": sha, "contract": "0.1", "hosts": ["testhost"], "requirements": []}
    d.update(over)
    return {k: v for k, v in d.items() if v is not None}


def wheel_bytes(tmp_path, name, version="v1"):
    pkg = fixture_copy(tmp_path, version, name=f"qa-{name}")
    out = tmp_path / f"qa-whl-{name}"
    out.mkdir()
    return wheel_of(pkg, out).read_bytes()


def h(b):
    return hashlib.sha256(b).hexdigest()


class Net:
    """A fake transport: address -> bytes | exception; records every call."""

    def __init__(self, routes=None):
        self.routes, self.calls = dict(routes or {}), []

    def __call__(self, url, *, sink, max_bytes, timeout_s, max_redirects):
        self.calls.append(url)
        got = self.routes.get(url)
        if isinstance(got, BaseException):
            raise got
        if got is None:
            raise TransportError("http-status", f"404 from {url}")
        sink(got)
        return url


def lst(*items):
    return json.dumps({"list_version": 1, "plugins": list(items)}).encode()


def mark1(pm, it, src="maker"):
    (av,) = pm.mark(ParsedList(ListSource(src, "https://l.invalid/p.json"), (it,)))
    return av


def staged(pm):
    f = pm.host.state_root / "downloads"
    return sorted(os.listdir(f)) if f.exists() else []


# =========================================================================== #
# (a) SECURITY
# =========================================================================== #
# ---- https only, every redirect checked before connecting ------------------ #
@pytest.mark.parametrize("location", [
    "http://127.0.0.1:{plain}/a.whl",                  # downgrade
    "https://user:pw@127.0.0.1:{plain}/a.whl",         # user information
    "https://127.0.0.1:{plain}@127.0.0.1:{plain}/x",   # user information disguised as a port
    "ftp://127.0.0.1:{plain}/a.whl",
    "file:///etc/passwd",
])
def test_qa_redirect_refused_before_connecting(ca, location):
    plain = PlainListener()
    loc = location.format(plain=plain.port)
    srv = RawTLS(ca[1], ca[2], lambda self, s, p: answer(s, 302, [("Location", loc), ("Content-Length", "0")]))
    try:
        with pytest.raises(TransportError) as exc:
            call(T(ca), srv.url("/a"))
        assert exc.value.code == "not-https", exc.value.code
        time.sleep(0.2)
        assert plain.accepts == 0, "the refused redirect target was dialled"
    finally:
        srv.close(); plain.close()


def test_qa_every_hop_is_checked_not_only_the_first(ca):
    """https -> https -> http: the SECOND redirect is the bad one."""
    plain = PlainListener()

    def hd(self, s, p):
        if p == "/1":
            answer(s, 302, [("Location", "/2"), ("Content-Length", "0")])
        else:
            answer(s, 301, [("Location", f"http://127.0.0.1:{plain.port}/3"), ("Content-Length", "0")])
    srv = RawTLS(ca[1], ca[2], hd)
    try:
        with pytest.raises(TransportError) as exc:
            call(T(ca), srv.url("/1"))
        assert exc.value.code == "not-https" and plain.accepts == 0
        assert len(srv.raw) == 2
    finally:
        srv.close(); plain.close()


def test_qa_redirect_limit_exactly_five(ca):
    def hd(self, s, p):
        n = int(p.strip("/"))
        if n == 99:
            answer(s, 200, [("Content-Length", "2")], b"ok")
        else:
            answer(s, 307, [("Location", f"/{n + 1}"), ("Content-Length", "0")])

    srv = RawTLS(ca[1], ca[2], hd)
    try:
        # negative control: 5 redirects (0->...->5 then /5 redirects to... ) build an explicit chain
        srv.handler = lambda self, s, p: (ok(s) if p == "/5"
                                          else answer(s, 302, [("Location", f"/{int(p[1:]) + 1}"),
                                                               ("Content-Length", "0")]))
        final, body = call(T(ca), srv.url("/0"))
        assert body == b"ok" and final.endswith("/5")             # 5 redirects followed
        srv.handler = lambda self, s, p: (ok(s) if p == "/6"
                                          else answer(s, 302, [("Location", f"/{int(p[1:]) + 1}"),
                                                               ("Content-Length", "0")]))
        before = len(srv.raw)
        with pytest.raises(TransportError) as exc:
            call(T(ca), srv.url("/0"))
        assert exc.value.code == "redirect-limit"
        assert len(srv.raw) - before == 6                         # never a 7th request
    finally:
        srv.close()


@pytest.mark.parametrize("status,headers,code", [
    (200, [("Content-Encoding", "gzip"), ("Content-Length", "2")], "http-status"),
    (203, [("Content-Length", "2")], "http-status"),
    (206, [("Content-Length", "2")], "http-status"),
    (304, [("Content-Length", "0")], "http-status"),
    (302, [("Content-Length", "0")], "http-status"),             # a redirect without a Location
])
def test_qa_status_and_encoding(ca, status, headers, code):
    srv = RawTLS(ca[1], ca[2], lambda self, s, p: answer(s, status, headers, b"ok"))
    try:
        with pytest.raises(TransportError) as exc:
            call(T(ca), srv.url("/x"))
        assert exc.value.code == code
        assert b"accept-encoding: identity" in srv.raw[0].lower()
    finally:
        srv.close()


def test_qa_default_transport_verifies_certificates(ca):
    """The library's own default (no context) must refuse a certificate from an unknown CA."""
    srv = RawTLS(ca[1], ca[2], lambda self, s, p: ok(s))
    try:
        with pytest.raises(TransportError) as exc:
            call(plugin_list.https_transport(), srv.url("/x"))
        assert exc.value.code == "unreachable"
        assert call(T(ca), srv.url("/x"))[1] == b"ok"            # negative control: trusted CA reads
    finally:
        srv.close()


_ENV_TRUST = r"""
import sys
from compose_plugins import plugin_list
url = sys.argv[1]
got = bytearray()
try:
    plugin_list.https_transport()(url, sink=got.extend, max_bytes=100, timeout_s=10, max_redirects=5)
    print("READ", bytes(got))
except plugin_list.TransportError as exc:
    print("REFUSED", exc.code)
"""


@pytest.mark.parametrize("var", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_qa_environment_trust_store_is_honoured_and_documented(ca, var, tmp_path):
    """REQ-PLIST-TRANSPORT: SSL_CERT_FILE and SSL_CERT_DIR
    are honoured, as Python's ssl defaults honour them, and the README states it. A child process
    with the test CA named ONLY by the variable reads through the default transport."""
    if var == "SSL_CERT_DIR":
        d = tmp_path / "certs"
        d.mkdir()
        hsh = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", str(ca[0])], capture_output=True,
                             text=True, check=True).stdout.strip()
        (d / f"{hsh}.0").write_bytes(Path(ca[0]).read_bytes())
        val = str(d)
    else:
        val = str(ca[0])
    srv = RawTLS(ca[1], ca[2], lambda self, s, p: ok(s))
    try:
        base = {k: v for k, v in os.environ.items() if k not in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
        ctl = subprocess.run([sys.executable, "-c", _ENV_TRUST, srv.url("/x")], env=base,
                             capture_output=True, text=True, timeout=60)
        assert ctl.stdout.startswith("REFUSED unreachable"), ctl.stdout + ctl.stderr   # negative control
        got = subprocess.run([sys.executable, "-c", _ENV_TRUST, srv.url("/x")], env={**base, var: val},
                             capture_output=True, text=True, timeout=60)
        assert got.stdout.startswith("READ b'ok'"), got.stdout + got.stderr
    finally:
        srv.close()
    readme = (Path(plugin_list.__file__).parents[1] / "README.md").read_text()
    assert var in readme and "Proxies are ignored" in readme


# ---- no credential of any kind --------------------------------------------- #
def test_qa_no_credentials_tokens_netrc_proxy_cookie(ca, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKENS[0])
    monkeypatch.setenv("GH_TOKEN", TOKENS[1])
    (tmp_path / ".netrc").write_text(f"machine 127.0.0.1 login qa password {TOKENS[2]}\n"
                                     f"default login qa password {TOKENS[2]}\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NETRC", str(tmp_path / ".netrc"))
    proxy = PlainListener()
    for v in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(v, f"http://qa:{TOKENS[3]}@127.0.0.1:{proxy.port}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    def hd(self, s, p):
        if p == "/list":        # a cookie and a 401 challenge on the first answer
            answer(s, 302, [("Location", "/art"), ("Set-Cookie", "sid=QACOOKIE; Path=/"),
                            ("WWW-Authenticate", 'Basic realm="x"'), ("Content-Length", "0")])
        else:
            ok(s)
    srv = RawTLS(ca[1], ca[2], hd)
    try:
        assert call(T(ca), srv.url("/list"))[1] == b"ok"
        # through read_list as well
        srv.handler = lambda self, s, p: ok(s, lst())
        plugin_list.read_list(ListSource("s", srv.url("/l.json")), transport=T(ca))
        assert len(srv.raw) == 3
        for raw in srv.raw:
            low = raw.lower()
            for hname in (b"authorization:", b"proxy-authorization:", b"cookie:"):
                assert hname not in low, raw
            for tok in TOKENS + ("QACOOKIE",):
                assert tok.encode() not in raw, raw
        assert proxy.accepts == 0                       # proxies are ignored
    finally:
        srv.close(); proxy.close()


def test_qa_no_credential_api_surface():
    """No setting, argument or environment variable names a credential: the module source reads no
    environment and no netrc, and uses neither urllib.request nor requests."""
    import ast
    tree = ast.parse(Path(plugin_list.__file__).read_text())
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
        {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    mods = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names} | \
        {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not {"environ", "getenv", "netrc"} & names, names & {"environ", "getenv", "netrc"}
    assert not {"netrc", "urllib.request", "requests", "http.cookiejar"} & mods
    hdr = {k.lower() for k in plugin_list._HEADERS}
    assert not hdr & {"authorization", "proxy-authorization", "cookie"}


# ---- whole-operation time limits: a slow drip, not only a stall ------------ #
def _drip(interval, n, header_first=True):
    def hd(self, s, p):
        if header_first:
            s.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {n}\r\nConnection: close\r\n\r\n".encode())
            for _ in range(n):
                if self.stop.wait(interval):
                    return
                s.sendall(b" ")
        else:
            for ch in b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * n:
                if self.stop.wait(interval):
                    return
                s.sendall(bytes([ch]))
    return hd


@pytest.mark.parametrize("where", ["body", "headers"])
def test_qa_list_read_ends_within_LIST_TIMEOUT_S_under_a_slow_drip(ca, monkeypatch, where):
    """REQ-PLIST-READ-BOUNDS: 'The read MUST end within LIST_TIMEOUT_S'; IF-PLIST-API: 'whole operations'.
    A server that sends one byte every 0.25 s never lets a single recv time out."""
    monkeypatch.setattr(plugin_list, "LIST_TIMEOUT_S", 1.0)
    srv = RawTLS(ca[1], ca[2], _drip(0.25, 40, header_first=(where == "body")))
    try:
        t0 = time.monotonic()
        with pytest.raises(ListUnreadable) as exc:
            plugin_list.read_list(ListSource("s", srv.url("/l.json")), transport=T(ca))
        took = time.monotonic() - t0
        assert exc.value.code == "timeout" and took < 2.5, f"{exc.value.code} after {took:.1f}s (limit 1 s)"
    finally:
        srv.close()


def test_qa_stall_negative_control(ca, monkeypatch):
    """Negative control for the drip test: a plain stall IS cut at the deadline."""
    monkeypatch.setattr(plugin_list, "LIST_TIMEOUT_S", 1.0)
    srv = RawTLS(ca[1], ca[2], lambda self, s, p: self.stop.wait(5))
    try:
        t0 = time.monotonic()
        with pytest.raises(ListUnreadable) as exc:
            plugin_list.read_list(ListSource("s", srv.url("/l.json")), transport=T(ca))
        assert exc.value.code == "timeout" and time.monotonic() - t0 < 2.5
    finally:
        srv.close()


def test_qa_size_cap_with_lying_content_length_and_chunked(ca):
    big = b" " * 5000

    def hd(self, s, p):
        if p == "/chunked":
            s.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            for _ in range(10):
                s.sendall(b"3e8\r\n" + b" " * 1000 + b"\r\n")
            s.sendall(b"0\r\n\r\n")
        else:
            answer(s, 200, [("Content-Length", "10")], big)        # says 10, sends 5000
    srv = RawTLS(ca[1], ca[2], hd)
    try:
        for p in ("/chunked", "/liar"):
            got = bytearray()
            try:
                T(ca)(srv.url(p), sink=got.extend, max_bytes=1000, timeout_s=5, max_redirects=5)
            except TransportError as exc:
                assert exc.code in ("too-large", "unreachable"), exc.code   # unreachable: cut short of its Content-Length
            assert len(got) <= 1000
    finally:
        srv.close()


# ---- the artifact rule ----------------------------------------------------- #
BAD_URLS = [
    "http://github.com/{r}/releases/download/v1/x.whl",
    "HTTPS://github.com/{r}/releases/download/v1/x.whl",
    "https://GitHub.com/{r}/releases/download/v1/x.whl",
    "https://github.com:443/{r}/releases/download/v1/x.whl",
    "https://u:@github.com/{r}/releases/download/v1/x.whl",
    "https://github.com/{r}/releases/download/v1/x.whl?a=1",
    "https://github.com/{r}/releases/download/v1/x.whl#f",
    "https://github.com/{r}/releases/download/v1/x.whl?",
    "https://github.com/{r}/releases/download/v1/x.whl#",
    "https://github.com/{r}/releases/download/./x.whl",
    "https://github.com/{r}/releases/download/../x.whl",
    "https://github.com/{r}/releases/download/v1/..",
    "https://github.com/{r}/releases/download/v1/.",
    "https://github.com/{r}/releases/download/v1%2F..%2Fv2/x.whl",
    "https://github.com/{r}/releases/download/v1/x%2ewhl",
    "https://github.com/{r}/releases/download/v1\\..\\v2/x.whl",
    "https://github.com/{r}/releases/download/v1/sub/x.whl",
    "https://github.com/{r}/releases/download//x.whl",
    "https://github.com/{r}/releases/download/v1/",
    "https://github.com/{r}/releases/download/v1/x.whl/",
    "https://github.com/{r}/releases/download/" + "a" * 201 + "/x.whl",
    "https://github.com/{r}/releases/download/v1/x\u0130.whl",        # non-ASCII letter
    "https://github.com/{r}/releases/download/v\u0661/x.whl",          # Arabic-Indic digit
    "https://github.com/{r}/releases/download/v1/x.whl\n",
    "https://github.com/someone-else/tool/releases/download/v1/x.whl",
    "https://github.com/{r}/releases/download/v1/x.whl ",
    "https://github.com./{r}/releases/download/v1/x.whl",
    "https://evil.invalid/{r}/releases/download/v1/x.whl",
    "https://github.com.evil.invalid/{r}/releases/download/v1/x.whl",
    "https://objects.githubusercontent.com/{r}/releases/download/v1/x.whl",
    "https://github.com/{r}/releases/tag/v1/x.whl",
    "https://github.com/{r}/archive/v1/x.whl",
    "https://github.com/{r}/../../other/repo/releases/download/v1/x.whl",
    "https://github.com/{r}/releases/download/../../other/repo/releases/download/v1/x.whl",
    "https://github.com//{r}/releases/download/v1/x.whl",
]
GOOD_URLS = [
    "https://github.com/{r}/releases/download/v1/x.whl",
    "https://github.com/{R}/releases/download/v1.0.0+b_1-x/hello_world-1.0.0-py3-none-any.whl",
    "https://github.com/{r}/releases/download/" + "a" * 200 + "/x.whl",
    "https://github.com/{r}/releases/download/..a/a..",                  # dots inside a segment
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_qa_artifact_rule_refuses(tmp_path, url):
    host, pm = make(tmp_path)
    u = url.format(r=REPO, R=REPO.upper())
    av = mark1(pm, item("a" * 64, artifact_url=u))
    assert av.status == "invalid", u
    assert [(r.code, r.text.split(":")[0]) for r in av.reasons] == [("bad-field", "artifact_url")], av.reasons
    # and a hand-made Entry of it is refused BEFORE any connection
    net = Net()
    e = Entry(D, "Hello", "Greets.", REPO, "1.0.0", u, "a" * 64, "0.1", ("testhost",), ())
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(e, transport=net)
    assert exc.value.code == "artifact-host" and net.calls == []
    assert staged(pm) == []


@pytest.mark.parametrize("url", GOOD_URLS)
def test_qa_artifact_rule_accepts(tmp_path, url):
    """negative control for the refusals above"""
    host, pm = make(tmp_path)
    u = url.format(r=REPO, R=REPO.upper())
    av = mark1(pm, item("a" * 64, artifact_url=u))
    assert av.status == "runnable", (u, av.reasons)


@pytest.mark.parametrize("repo", [".", "..", "a/..", "../b", "a/b/c", "a", "a/" + "b" * 101, "a b/c", "a/b\u200e"])
def test_qa_repository_rule(tmp_path, repo):
    host, pm = make(tmp_path)
    av = mark1(pm, item("a" * 64, repository=repo, artifact_url=art(repo="a/b")))
    assert av.status == "invalid" and "repository" in " ".join(r.text for r in av.reasons)


def test_qa_hand_made_entry_of_other_repository_refused(tmp_path):
    host, pm = make(tmp_path)
    net = Net()
    e = Entry(D, "Hello", "Greets.", REPO, "1.0.0", art(repo="someone/else"), "a" * 64, "0.1", ("testhost",), ())
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(e, transport=net)
    assert exc.value.code == "artifact-host" and net.calls == []
    # case only: allowed (negative control); the transport is reached
    e2 = Entry(D, "Hello", "Greets.", REPO, "1.0.0", art(repo=REPO.upper()), "a" * 64, "0.1", ("testhost",), ())
    with pytest.raises(FetchRefused):
        pm.fetch(e2, transport=net)
    assert net.calls == [art(repo=REPO.upper())]


# ---- sha256 pinned before the file is opened -------------------------------- #
def test_qa_sha_checked_before_anything_opens_the_file(tmp_path, monkeypatch):
    host, pm = make(tmp_path)
    good = wheel_bytes(tmp_path, "w")
    opened = []
    real_zip, real_rm = zipfile.ZipFile.__init__, plugin_list.read_manifest

    def spy_zip(self, file, *a, **k):
        opened.append(("zip", str(file)))
        return real_zip(self, file, *a, **k)

    def spy_rm(p, *a, **k):
        opened.append(("read_manifest", str(p)))
        return real_rm(p, *a, **k)
    monkeypatch.setattr(zipfile.ZipFile, "__init__", spy_zip)
    monkeypatch.setattr(plugin_list, "read_manifest", spy_rm)
    wrong = h(good)[:-1] + ("0" if h(good)[-1] != "0" else "1")
    av = mark1(pm, item(wrong))
    net = Net({art(): good})                  # a VALID wheel, wrong pin: only the pin can refuse it
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(av, transport=net)
    assert exc.value.code == "sha-mismatch" and wrong in str(exc.value) and h(good) in str(exc.value)
    assert opened == [], f"the file was opened before the pin was checked: {opened}"
    assert staged(pm) == []
    # negative control: the right pin -> staged, and only THEN is the file opened
    av = mark1(pm, item(h(good)))
    p = pm.fetch(av, transport=Net({art(): good}))
    assert p == pm.host.state_root / "downloads" / f"{h(good)}.whl" and opened
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    assert oct(os.stat(p.parent).st_mode & 0o777) == "0o700"


def test_qa_manifest_compared_version(tmp_path):
    host, pm = make(tmp_path)
    good = wheel_bytes(tmp_path, "w")
    av = mark1(pm, item(h(good), version="9.9.9"))
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(av, transport=Net({art(): good}))
    assert exc.value.code == "manifest-mismatch" and "version" in str(exc.value) and "9.9.9" in str(exc.value)
    assert staged(pm) == []


# ---- hostile list input ---------------------------------------------------- #
HOSTILE = [
    (b"[]", "bad-shape"),
    (b'"x"', "bad-shape"),
    (b"null", "bad-shape"),
    (b'{"list_version": 1}', "bad-shape"),
    (b'{"plugins": []}', "bad-shape"),
    (b'{"list_version": 1, "plugins": {}}', "bad-shape"),
    (b'{"list_version": 1, "plugins": [], "x": 1}', "bad-shape"),
    (b'{"list_version": 2, "plugins": []}', "list-version"),
    (b'{"list_version": "1", "plugins": []}', "list-version"),
    (b'{"list_version": 1.0, "plugins": []}', "list-version"),
    (b'{"list_version": true, "plugins": []}', "list-version"),
    (b'{"list_version": 1, "list_version": 1, "plugins": []}', "not-json"),
    (b'{"list_version": 1, "plugins": [{"a": 1, "a": 2}]}', "not-json"),
    (b'{"list_version": 1, "plugins": [NaN]}', "not-json"),
    (b'{"list_version": 1, "plugins": [Infinity]}', "not-json"),
    (b'{"list_version": 1, "plugins": [-Infinity]}', "not-json"),
    (b'{"list_version": 1, "plugins": [1e999]}', "not-json"),
    (b'{"list_version": 1, "plugins": ' + b"[" * 64 + b"]" * 64 + b"}", "not-json"),
    (b"\xef\xbb\xbf{}", "not-json"),
    (b"\xff\xfe{}", "not-json"),
    (b'{"list_version": 1, "plugins": []} trailing', "not-json"),
    (b"", "not-json"),
]


@pytest.mark.parametrize("raw,code", HOSTILE)
def test_qa_hostile_list_refused(raw, code):
    net = Net({"https://l.invalid/p.json": raw})
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("s", "https://l.invalid/p.json"), transport=net)
    assert exc.value.code == code, (raw[:60], exc.value.code, str(exc.value))
    assert "\n" not in str(exc.value)


def test_qa_nesting_63_is_read_negative_control():
    raw = b'{"list_version": 1, "plugins": ' + b"[" * 62 + b"]" * 62 + b"}"
    net = Net({"https://l.invalid/p.json": raw})
    assert len(plugin_list.read_list(ListSource("s", "https://l.invalid/p.json"), transport=net).items) == 1


@pytest.mark.parametrize("field,value", [
    ("name", "Hello\u202eevil"), ("name", "a\nb"), ("description", "x\u2066y"), ("name", "x\x00"),
    ("description", "x\u2028y"), ("name", ""), ("name", "n" * 81), ("description", "d" * 201),
    ("name", 5), ("hosts", []), ("hosts", ["testhost", "testhost"]), ("hosts", ["h"] * 9),
    ("requirements", "x"), ("requirements", [""]), ("requirements", ["r"] * 17), ("platforms", ["beos"]),
    ("platforms", []), ("platforms", ["linux", "linux"]), ("requires_python", ">=3"), ("requires_python", "3.10"),
    ("requires_python", ">=3.10.1"), ("contract", "0.1.0"), ("contract", 0.1), ("sha256", "A" * 64),
    ("sha256", "a" * 63), ("version", 1), ("domain", "Bad-Domain"), ("repository", "x"),
])
def test_qa_entry_field_faults(tmp_path, field, value):
    host, pm = make(tmp_path)
    av = mark1(pm, item("a" * 64, **{field: value}))
    assert av.status == "invalid" and any(field in r.text for r in av.reasons), (field, value, av.reasons)
    assert av.entry is None


def test_qa_one_bad_entry_never_stops_the_others(tmp_path):
    host, pm = make(tmp_path)
    items = (5, "x", None, [], item("a" * 64, rating=5), item("b" * 64, domain="other_one"))
    out = pm.mark(ParsedList(ListSource("s", "https://l.invalid/p.json"), items))
    assert [a.status for a in out] == ["invalid"] * 5 + ["runnable"]
    assert [a.label for a in out][:4] == ["entry 1", "entry 2", "entry 3", "entry 4"]


def test_qa_501_entries_too_large_500_read():
    for n, ok in ((500, True), (501, False)):
        net = Net({"https://l.invalid/p.json": lst(*[{}] * n)})
        if ok:
            assert len(plugin_list.read_list(ListSource("s", "https://l.invalid/p.json"), transport=net).items) == 500
        else:
            with pytest.raises(ListUnreadable) as exc:
                plugin_list.read_list(ListSource("s", "https://l.invalid/p.json"), transport=net)
            assert exc.value.code == "too-large"


@pytest.mark.parametrize("addr", ["http://l.invalid/p.json", "file:///etc/passwd", "/etc/passwd", "p.json",
                                  "https://u:p@l.invalid/p.json", "https:///p.json", "https://l.invalid:99999/p",
                                  " https://l.invalid/p.json", "https://l.invalid/p .json"])
def test_qa_bad_list_address_refused_before_transport(addr):
    net = Net()
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("s", addr), transport=net)
    assert exc.value.code == "not-https" and net.calls == []


# =========================================================================== #
# (b) SEVERAL SOURCES
# =========================================================================== #
def _app(tmp_path, sources, routes, env=None):
    host, pm = make(tmp_path, auth=lambda e: e.get("_ident"))
    net = Net(routes)
    app = web.make_app(pm, list_sources=sources, list_transport=net, list_environment=env)
    return pm, app, net


def test_qa_two_sources_same_domain_labelled_never_merged(tmp_path):
    a, b = ListSource("maker", "https://a.invalid/p.json"), ListSource("other", "https://b.invalid/p.json")
    ia, ib = item("a" * 64), item("b" * 64, repository="o2/r2", artifact_url=art(repo="o2/r2"))
    pm, app, net = _app(tmp_path, (a, b), {a.address: lst(ia), b.address: lst(ib)})
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK"
    import re
    arts = re.findall(r"<article .*?</article>", page)
    assert len(arts) == 2
    assert '<p class="pm-source-label">maker</p>' in arts[0] and '<p class="pm-source-label">other</p>' in arts[1]
    assert page.index('pm-source-name">maker') < page.index('pm-source-name">other')
    res = pm.available((a, b), transport=net)
    assert [r.source.name for r in res] == ["maker", "other"]
    assert [[x.source for x in r.entries] for r in res] == [["maker"], ["other"]]


def test_qa_unreadable_source_one_line_others_show(tmp_path):
    a, b, c = (ListSource(n, f"https://{n}.invalid/p.json") for n in "abc")
    pm, app, net = _app(tmp_path, (a, b, c), {a.address: lst(item("a" * 64)),
                                             b.address: TransportError("unreachable", "b down"),
                                             c.address: lst(item("c" * 64))})
    install(pm, fixture_copy(tmp_path, "v1"))
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK" and page.count('class="pm-list-missing"') == 1
    assert '<p class="pm-list-missing">The list &quot;b&quot; could not be read: unreachable: https://b.invalid/p.json</p>' in page
    assert "b down" not in page        # a transport's own text is never shown
    assert page.count("<article ") == 2 and "hello_world" in page.split('class="pm-available"')[0]
    for bad in ("Traceback", "TransportError", "ListUnreadable"):
        assert bad not in page


def test_qa_callable_reconfigure_no_restart_cache_by_name_and_address(tmp_path, monkeypatch):
    settings = {"v": (ListSource("maker", "https://a.invalid/p.json"),)}
    routes = {"https://a.invalid/p.json": lst(item("a" * 64)), "https://a2.invalid/p.json": lst(item("a" * 64)),
              "https://b.invalid/p.json": lst(item("b" * 64))}
    pm, app, net = _app(tmp_path, lambda: settings["v"], routes)
    wsgi(app, "", "/")
    settings["v"] = (ListSource("maker", "https://a2.invalid/p.json"),)          # re-addressed
    st, _, page = wsgi(app, "", "/")
    assert net.calls == ["https://a.invalid/p.json", "https://a2.invalid/p.json"]
    settings["v"] = (ListSource("renamed", "https://a2.invalid/p.json"),)        # renamed
    st, _, page = wsgi(app, "", "/")
    assert 'pm-source-name">renamed' in page and 'pm-source-name">maker' not in page
    assert net.calls[-1] == "https://a2.invalid/p.json" and len(net.calls) == 3
    # a fetch posted for the old name is 404, without touching the transport
    n = len(net.calls)
    st, _, _ = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D})
    assert st.startswith("404") and len(net.calls) == n
    # an invalid set returned later: one line, the previous set not used
    settings["v"] = (ListSource("x", "http://x.invalid/p.json"),)
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK" and page.count('class="pm-list-missing"') == 1 and "bad-sources" in page
    assert "<article " not in page and 'class="pm-available"' not in page
    st, _, _ = wsgi(app, "", "/list/fetch", "POST", {"source": "renamed", "domain": D})
    assert st.startswith("404")


def test_qa_failure_ttl(tmp_path, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(plugin_list, "now", lambda: t[0])
    a = ListSource("a", "https://a.invalid/p.json")
    pm, app, net = _app(tmp_path, (a,), {a.address: TransportError("timeout", "slow")})
    for dt in (0, 5, 29):
        t[0] = 1000.0 + dt
        wsgi(app, "", "/")
    assert len(net.calls) == 1
    t[0] = 1031.0
    wsgi(app, "", "/")
    assert len(net.calls) == 2


# =========================================================================== #
# (d) INSTALL ONLY THROUGH CONSENT; STAGED FILE DELETED AT THE END
# =========================================================================== #
def _listed_app(tmp_path, version="v1"):
    data = wheel_bytes(tmp_path, "L" + version, version)
    from compose_plugins.package import read_manifest
    p = tmp_path / f"probe-{version}.whl"
    p.write_bytes(data)
    ver = read_manifest(p).data["version"]
    it = item(h(data), version=ver)
    a = ListSource("maker", "https://a.invalid/p.json")
    pm, app, net = _app(tmp_path, (a,), {a.address: lst(it), art(): data})
    return pm, app, net, data


def _snap(pm):
    root = pm.host.state_root
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
            and "downloads" not in p.parts}


def test_qa_fetch_alone_installs_nothing(tmp_path):
    pm, app, net, data = _listed_app(tmp_path)
    wsgi(app, "", "/")
    before = _snap(pm)
    st, _, page = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D})
    assert st == "200 OK" and "install/decide" in page
    assert _snap(pm) == before and pm.state(D) == "available"
    assert staged(pm) == [f"{h(data)}.whl"]


def _decide(app, page, decision, action="install/decide"):
    import html as H
    import re
    fields = dict(re.findall(r"name=['\"]([a-z_0-9:]+)['\"] value=['\"]([^'\"]*)['\"]", page))
    fields = {k: H.unescape(v) for k, v in fields.items() if k != "csrf"}
    fields["decision"] = decision
    return wsgi(app, "", "/" + action, "POST", fields)


@pytest.mark.parametrize("decision", ["accept", "refuse"])
def test_qa_staged_deleted_on_accept_and_on_refuse(tmp_path, decision):
    pm, app, net, data = _listed_app(tmp_path)
    wsgi(app, "", "/")
    st, _, page = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D})
    assert staged(pm) == [f"{h(data)}.whl"]
    st2, _, _ = _decide(app, page, decision)
    assert staged(pm) == [], (decision, st2, staged(pm))
    assert pm.state(D) == ("installed" if decision == "accept" else "available"), (decision, st2)


def test_qa_upgrade_of_disabled_plugin(tmp_path):
    """REQ-PLIST-UPGRADE: a disabled install is offered no upgrade: the
    entry shows `installed 1.0.0` and no button, and list/fetch refuses it before any download.
    Negative control: the same install, enabled, is offered `review upgrade`."""
    pm, app, net, data = _listed_app(tmp_path, "v2")
    install(pm, fixture_copy(tmp_path, "v1"))
    pm.enable(D, operator="op")
    st, _, page = wsgi(app, "", "/")
    assert "review upgrade" in page                     # negative control: enabled is offered
    pm.disable(D, operator="op")
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK" and "installed 1.0.0" in page and "review upgrade" not in page
    asked = len(net.calls)
    st, _, page = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D})
    assert st == "409 Conflict" and len(net.calls) == asked and staged(pm) == []
    assert pm.state(D) == "disabled"


# ---- a body with a correct Content-Length ------------------------------------ #
@pytest.mark.parametrize("framing", ["content-length", "chunked", "close-delimited"])
def test_qa_a_normal_200_is_read(ca, framing):
    """REQ-PLIST-TRANSPORT / IF-PLIST-API: a 200 with identity encoding is the success case. GitHub's
    raw and release-asset hosts answer with Content-Length. Negative control: close-delimited."""
    body = b"x" * 70000

    def hd(self, s, p):
        if framing == "content-length":
            answer(s, 200, [("Content-Length", str(len(body)))], body)
        elif framing == "chunked":
            s.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            s.sendall(b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n")
        else:
            ok(s, body)
    srv = RawTLS(ca[1], ca[2], hd)
    try:
        final, got = call(T(ca), srv.url("/a.whl"), max_bytes=10 ** 6)
        assert got == body
    finally:
        srv.close()


def test_qa_read_list_with_content_length(ca):
    body = lst()
    srv = RawTLS(ca[1], ca[2], lambda self, s, p: answer(s, 200, [("Content-Length", str(len(body)))], body))
    try:
        assert plugin_list.read_list(ListSource("s", srv.url("/p.json")), transport=T(ca)).items == ()
    finally:
        srv.close()
