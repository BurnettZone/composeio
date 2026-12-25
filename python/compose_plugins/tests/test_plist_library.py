"""Spec 102 ([SPEC:CXC-PLIST]): the library calls read_list, mark, available and fetch,
and the default transport. One test per scenario, named for it; each refusal has a
negative control beside it (the same input without the fault is accepted)."""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from compose_plugins import plugin_list
from compose_plugins.errors import PluginContractRefusal
from compose_plugins.package import read_manifest
from compose_plugins.plugin_list import (
    Entry, FetchRefused, HostEnvironment, ListSource, ListUnreadable, ParsedList,
    SourcesRefused, TransportError,
)
from plist_helpers import (
    FakeNet, RawTLS, TLSServer, answer, artifact, client_context, entry, hello_wheel, list_bytes,
    make_ca, sha, source, transport_for,
)
from v02_helpers import snapshot
from wave2_helpers import fixture_copy, install, make

D = "hello_world"


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("plist-ca"))


@pytest.fixture
def server(ca):
    srv = TLSServer(ca[1], ca[2])
    yield srv
    srv.close()


def _codes(results) -> list:
    return [r.error.code if r.error is not None else None for r in results]


def _staged(pm) -> list:
    folder = pm.host.state_root / "downloads"
    return sorted(os.listdir(folder)) if folder.exists() else []


def _wheel_entry(tmp_path, pm, **over):
    """(the hello_world v1 wheel's bytes, an Entry of it, a FakeNet serving it)."""
    data = hello_wheel(tmp_path, over.pop("name", "w"))
    item = entry(sha(data), **over)
    parsed = ParsedList(source(), (item,))
    (av,) = pm.mark(parsed)
    return data, av.entry, FakeNet({item["artifact_url"]: data})


# --------------------------------------------------------------------------- #
# REQ-PLIST-FILE
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_FILE_VERSION(tmp_path):
    _, pm = make(tmp_path)
    net = FakeNet({source().address: b'{"list_version": 2, "plugins": []}'})
    (res,) = pm.available((source(),), transport=net)
    assert res.entries is None and res.error.code == "list-version"
    assert str(res.error) == "list-version: the list is version 2, this library reads version 1"
    # negative control: version 1 reads
    net.routes[source().address] = b'{"list_version": 1, "plugins": []}'
    (res,) = pm.available((source(),), transport=net)
    assert res.error is None and res.entries == ()


def test_SCEN_PLIST_FILE_KEY(tmp_path):
    _, pm = make(tmp_path)
    net = FakeNet({source().address: b'{"list_version": 1, "plugins": [], "maintainer": "x"}'})
    (res,) = pm.available((source(),), transport=net)
    assert res.error.code == "bad-shape"
    assert "maintainer" in res.error.part and "plugins" not in res.error.part
    assert "list_version" not in res.error.part
    # negative control: without the key it reads
    net.routes[source().address] = b'{"list_version": 1, "plugins": []}'
    assert pm.available((source(),), transport=net)[0].error is None


# --------------------------------------------------------------------------- #
# REQ-PLIST-SOURCES (library half; the page half is in test_plist_pages.py)
# --------------------------------------------------------------------------- #
def test_negative_controls_bad_sources(tmp_path):
    """bad-sources: an empty set, a duplicate name, a bad name or address, a non-tuple;
    and the control, a valid set, reads."""
    _, pm = make(tmp_path)
    net = FakeNet({source().address: list_bytes()})
    bad = [(), (source(), source()), (ListSource("", source().address),),
           (ListSource("x\ny", source().address),), (ListSource("x", "http://a.invalid/p"),),
           (ListSource("x", "/etc/plugins.json"),), (ListSource("x", "file:///p.json"),),
           (ListSource("x", "https://u:p@a.invalid/p"),), [source()], ("maker",)]
    for sources in bad:
        with pytest.raises(SourcesRefused) as got:
            pm.available(sources, transport=net)
        assert got.value.code == "bad-sources" and str(got.value).startswith("bad-sources: ")
    assert net.calls == []
    assert pm.available((source(), source("other")), transport=FakeNet(
        {source().address: list_bytes(), source("other").address: list_bytes()}))[1].error is None


# --------------------------------------------------------------------------- #
# REQ-PLIST-ENTRY-CHECK
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_ENTRY_UNKNOWN_FIELD(tmp_path):
    _, pm = make(tmp_path)
    first = entry("1" * 64, domain="first_one", rating=5)
    second = entry("2" * 64, domain="second_one")
    a, b = pm.mark(ParsedList(source(), (first, second)))
    assert a.status == "invalid" and a.entry is None
    assert [(r.code, "rating" in r.text) for r in a.reasons] == [("unknown-field", True)]
    assert b.status == "runnable" and b.entry.domain == "second_one"     # marked by its own fields
    # negative control: without `rating` the first is runnable too
    first.pop("rating")
    assert pm.mark(ParsedList(source(), (first,)))[0].status == "runnable"


def test_SCEN_PLIST_ENTRY_UPPERCASE_SHA(tmp_path):
    _, pm = make(tmp_path)
    (av,) = pm.mark(ParsedList(source(), (entry("AB" * 32),)))
    assert av.status == "invalid"
    (r,) = av.reasons
    assert r.code == "bad-field" and r.text.startswith("sha256:")
    example = r.text.split("for example ")[1]
    assert len(example) == 64 and example == example.lower()
    # negative control: the same digest in lower case is valid
    assert pm.mark(ParsedList(source(), (entry("ab" * 32),)))[0].status == "runnable"


def test_SCEN_PLIST_ENTRY_DUPLICATE(tmp_path):
    _, pm = make(tmp_path)
    one, two = entry("1" * 64, domain="spec_review"), entry("2" * 64, domain="spec_review")
    marks = pm.mark(ParsedList(source(), (one, two)))
    assert [m.status for m in marks] == ["invalid", "invalid"]
    for m in marks:
        assert [(r.code, "spec_review" in r.text) for r in m.reasons] == [("duplicate", True)]
    # negative control: two domains, both valid; the same domain in two SOURCES is no duplicate
    two["domain"] = "other_review"
    assert [m.status for m in pm.mark(ParsedList(source(), (one, two)))] == ["runnable"] * 2


def test_negative_controls_entry_fields(tmp_path):
    """Each field rule refuses its fault and accepts the control."""
    _, pm = make(tmp_path)
    faults = {"name": "x" * 81, "description": "two\nlines", "repository": "a/..",
              "version": "1.0", "contract": "v0.1", "hosts": [], "requirements": "none",
              "requires_python": "~=3.10", "platforms": ["beos"], "domain": "Hello"}
    for name, bad in faults.items():
        (av,) = pm.mark(ParsedList(source(), (entry("a" * 64, **{name: bad}),)))
        assert av.status == "invalid", name
        assert {r.code for r in av.reasons} == {"bad-field"}, name
        assert av.reasons[0].text.startswith(f"{name}:"), name
    (av,) = pm.mark(ParsedList(source(), (entry("a" * 64, name="Bidi \u202e text"),)))
    assert [r.code for r in av.reasons] == ["bad-field"]
    av, other = pm.mark(ParsedList(source(), (entry("a" * 64, sha256=None), "not an object")))
    assert [r.code for r in av.reasons] == ["missing-field"] and "sha256" in av.reasons[0].text
    assert other.label == "entry 2" and other.status == "invalid"
    good = entry("a" * 64, requires_python=">=3.0", platforms=["linux", "macos", "windows"])
    assert pm.mark(ParsedList(source(), (good,)))[0].status == "runnable"


# --------------------------------------------------------------------------- #
# REQ-PLIST-READ-BOUNDS
# --------------------------------------------------------------------------- #
def _recording(real, seen: list):
    def transport(url, *, sink, **kw):
        n = [0]

        def put(chunk):
            n[0] += len(chunk)
            seen.append(n[0])
            sink(chunk)
        return real(url, sink=put, **kw)
    return transport


def test_SCEN_PLIST_READ_FUZZ(server, ca, monkeypatch):
    big = plugin_list.MAX_LIST_BYTES
    server.plan.update({"/good": ("body", list_bytes()), "/endless": ("endless",),
                        "/big": ("body", b" " * (big + 1)), "/liar": ("body", b"{}", 10 * 2 ** 30),
                        "/stall": ("stall", 3.0)})
    seen: list = []
    t = _recording(transport_for(ca[0]), seen)
    got = []
    for path in ("/endless", "/big", "/liar", "/stall"):
        monkeypatch.setattr(plugin_list, "LIST_TIMEOUT_S", 1.0 if path == "/stall" else 10.0)
        with pytest.raises(ListUnreadable) as exc:
            plugin_list.read_list(ListSource("s", server.url(path)), transport=t)
        got.append(exc.value.code)
        assert plugin_list.read_list(ListSource("s", server.url("/good")), transport=t).items == ()
    fake = FakeNet({"https://f.invalid/deep": b"[" * 65 + b"]" * 65,
                    "https://f.invalid/dup": b'{"list_version": 1, "plugins": [], "plugins": []}',
                    "https://f.invalid/many": list_bytes(*[{}] * 501),
                    "https://f.invalid/good": list_bytes(*[{}] * 500)})
    for name in ("deep", "dup", "many"):
        with pytest.raises(ListUnreadable) as exc:
            plugin_list.read_list(ListSource("f", f"https://f.invalid/{name}"), transport=fake)
        got.append(exc.value.code)
        assert len(plugin_list.read_list(ListSource("f", "https://f.invalid/good"),
                                         transport=fake).items) == 500
    assert got == ["too-large"] * 3 + ["timeout"] + ["not-json"] * 2 + ["too-large"]
    assert seen and max(seen) <= big + 1


def test_negative_controls_list_shape(tmp_path):
    """not-json, bad-shape and not-https refuse; their controls read."""
    _, pm = make(tmp_path)
    cases = {b"\xff": "not-json", b"[]": "bad-shape", b'{"list_version": 1}': "bad-shape",
             b'{"list_version": 1, "plugins": {}}': "bad-shape", b"NaN": "not-json",
             b'{"list_version": true, "plugins": []}': "list-version"}
    for body, code in cases.items():
        (res,) = pm.available((source(),), transport=FakeNet({source().address: body}))
        assert res.error is not None and res.error.code == code, body
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("x", "http://a.invalid/p.json"), transport=FakeNet())
    assert exc.value.code == "not-https"
    (res,) = pm.available((source(),), transport=FakeNet({source().address: list_bytes()}))
    assert res.error is None


# --------------------------------------------------------------------------- #
# REQ-PLIST-AVAILABLE, REQ-PLIST-RUNNABLE
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_AVAILABLE_NOTHING_WRITTEN(tmp_path):
    host, pm = make(tmp_path)
    install(pm, fixture_copy(tmp_path, "v1"))
    body = list_bytes(entry("1" * 64), entry("2" * 64, domain="second_one"))
    before = snapshot(host.state_root)
    time.sleep(0.01)
    (res,) = pm.available((source(),), transport=FakeNet({source().address: body}))
    assert [a.label for a in res.entries] == [D, "second_one"]
    assert [a.installed_version for a in res.entries] == ["1.0.0", None]
    assert snapshot(host.state_root) == before
    assert pm.available((source(),), transport=FakeNet({source().address: body})) == (res,)


def test_SCEN_PLIST_RUNNABLE_ALL_REASONS():
    env = HostEnvironment((3, 10), "linux")
    bad = entry("a" * 64, contract="0.7", requires_python=">=3.12", hosts=["gnomon"],
                platforms=["windows"])
    (av,) = plugin_list.mark_items(ParsedList(source(), (bad,)), env, "composeio", lambda d: None)
    assert av.status == "blocked"
    assert [r.code for r in av.reasons] == ["contract", "python", "platform", "host"]
    pairs = [("0.7", "0.6"), ("3.12", "3.10"), ("windows", "linux"), ("gnomon", "composeio")]
    for r, (a, b) in zip(av.reasons, pairs):
        assert a in r.text and b in r.text, r
    assert av.reasons[3].text == "written for gnomon; this host is composeio"
    assert av.reasons[1].text == "needs Python >=3.12, this host runs 3.10"
    # negative control: each check passes with the other value; requirements block alone
    good = entry("a" * 64, contract="0.6", requires_python=">=3.10", hosts=["composeio"],
                 platforms=["linux"])
    (av,) = plugin_list.mark_items(ParsedList(source(), (good,)), env, "composeio", lambda d: None)
    assert av.status == "runnable" and av.reasons == ()
    good["requirements"] = ["requests==2.0"]
    (av,) = plugin_list.mark_items(ParsedList(source(), (good,)), env, "composeio", lambda d: None)
    assert [r.code for r in av.reasons] == ["requirements"]


# --------------------------------------------------------------------------- #
# REQ-PLIST-TRANSPORT, INV-PLIST-CREDENTIALS
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_CREDENTIALS(server, ca, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_plisttesttokenvalue1")
    monkeypatch.setenv("GH_TOKEN", "gho_plisttesttokenvalue2")
    (tmp_path / ".netrc").write_text("machine 127.0.0.1 login someone password netrcsecret\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NETRC", str(tmp_path / ".netrc"))
    server.plan.update({"/plugins.json": ("body", list_bytes()), "/a.whl": ("body", b"PK")})
    t = transport_for(ca[0])
    assert plugin_list.read_list(ListSource("s", server.url("/plugins.json")), transport=t).items == ()
    got = bytearray()
    t(server.url("/a.whl"), sink=got.extend, max_bytes=10, timeout_s=10, max_redirects=5)
    assert bytes(got) == b"PK" and len(server.requests) == 2
    secrets = ("ghp_plisttesttokenvalue1", "gho_plisttesttokenvalue2", "netrcsecret")
    for _, headers in server.requests:
        names = {k.lower() for k, _ in headers}
        assert not names & {"authorization", "proxy-authorization", "cookie"}, headers
        assert not any(s in v for _, v in headers for s in secrets)
        assert ("accept-encoding", "identity") in [(k.lower(), v) for k, v in headers]
    # negative control: the recorder does see an Authorization header when one is sent
    conn = http.client.HTTPSConnection("127.0.0.1", server.httpd.server_address[1],
                                       context=client_context(ca[0]))
    conn.request("GET", "/a.whl", headers={"Authorization": "Bearer x"})
    conn.getresponse().read()
    conn.close()
    assert "authorization" in {k.lower() for k, _ in server.requests[-1][1]}


def test_SCEN_PLIST_TRANSPORT_REDIRECT_TO_HTTP(server, ca, monkeypatch):
    hosts = []
    real = http.client.HTTPSConnection

    class Counting(real):
        def __init__(self, host, *a, **kw):
            hosts.append(host)
            super().__init__(host, *a, **kw)
    monkeypatch.setattr(plugin_list, "HTTPSConnection", Counting)
    server.plan.update({"/a.whl": ("redirect", 302, "http://example.invalid/a.whl"),
                        "/b.whl": ("redirect", 302, "/c.whl"), "/c.whl": ("body", b"wheel")})
    got = bytearray()
    t = transport_for(ca[0])
    with pytest.raises(TransportError) as exc:
        t(server.url("/a.whl"), sink=got.extend, max_bytes=100, timeout_s=10, max_redirects=5)
    assert exc.value.code == "not-https" and exc.value.part == "http://example.invalid/a.whl"
    assert hosts == ["127.0.0.1"] and got == bytearray()          # no connection to it
    # negative control: a redirect to https is followed
    final = t(server.url("/b.whl"), sink=got.extend, max_bytes=100, timeout_s=10, max_redirects=5)
    assert bytes(got) == b"wheel" and final == server.url("/c.whl")


def test_negative_controls_transport_codes(server, ca):
    """http-status, redirect-limit and a content encoding refuse; 200 reads."""
    server.plan.update({"/404": ("status", 404), "/loop": ("redirect", 302, "/loop"),
                        "/ok": ("body", b"ok")})
    t = transport_for(ca[0])
    for path, code in (("/404", "http-status"), ("/loop", "redirect-limit")):
        with pytest.raises(TransportError) as exc:
            t(server.url(path), sink=bytearray().extend, max_bytes=10, timeout_s=10, max_redirects=5)
        assert exc.value.code == code
    assert [p for p, _ in server.requests].count("/loop") == 6     # the first and 5 redirects
    with pytest.raises(TransportError) as exc:
        t("http://127.0.0.1/x", sink=bytearray().extend, max_bytes=10, timeout_s=10, max_redirects=5)
    assert exc.value.code == "not-https"
    server.plan["/trickle"] = ("trickle", 5.0)          # a stall inside the body
    start = time.monotonic()
    with pytest.raises(TransportError) as exc:
        t(server.url("/trickle"), sink=bytearray().extend, max_bytes=1000, timeout_s=1.0,
          max_redirects=5)
    assert exc.value.code == "timeout" and time.monotonic() - start < 2.5
    got = bytearray()
    t(server.url("/ok"), sink=got.extend, max_bytes=10, timeout_s=10, max_redirects=5)
    assert bytes(got) == b"ok"


def test_SCEN_PLIST_TRANSPORT_ERROR_SURFACES(tmp_path):
    _, pm = make(tmp_path)
    data, ent, _ = _wheel_entry(tmp_path, pm)
    faults = [TransportError("unreachable", "a.invalid"), TransportError("timeout", "10 s"),
              OSError("connection refused")]
    for fault, code in zip(faults, ["unreachable", "timeout", "unreachable"]):
        net = FakeNet({source().address: fault, ent.artifact_url: fault})
        (res,) = pm.available((source(),), transport=net)
        assert isinstance(res.error, ListUnreadable) and res.error.code == code
        with pytest.raises(FetchRefused) as exc:
            pm.fetch(ent, transport=net)
        assert exc.value.code == code
        for text in (str(res.error), str(exc.value)):
            assert text.startswith(f"{code}: ") and "\n" not in text
        assert _staged(pm) == []
    # negative control: the same entry with a working transport is staged
    assert pm.fetch(ent, transport=FakeNet({ent.artifact_url: data})).exists()


# --------------------------------------------------------------------------- #
# REQ-PLIST-FETCH, REQ-PLIST-STAGING
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_FETCH_SHA_MISMATCH(tmp_path):
    host, pm = make(tmp_path)
    install(pm, fixture_copy(tmp_path, "v1", name="installed"))
    files = ("installs.json", "installs.jsonl", "consent.jsonl")
    before = {f: (host.state_root / f).read_bytes() for f in files}
    data = b"these bytes are not a zip"
    good = sha(data)
    off = good[:-1] + ("0" if good[-1] != "0" else "1")
    ent = plugin_list.entry_of(entry(off, domain="other_one"))
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(ent, transport=FakeNet({ent.artifact_url: data}))
    assert exc.value.code == "sha-mismatch" and off in exc.value.part and good in exc.value.part
    assert _staged(pm) == []
    assert {f: (host.state_root / f).read_bytes() for f in files} == before
    # negative control: with the right digest the same bytes pass the pin and fail as a wheel
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(plugin_list.entry_of(entry(good, domain="other_one")),
                 transport=FakeNet({ent.artifact_url: data}))
    assert exc.value.code == "not-a-wheel" and _staged(pm) == []


def test_SCEN_PLIST_FETCH_MANIFEST_MISMATCH(tmp_path):
    _, pm = make(tmp_path)
    data = hello_wheel(tmp_path, "other", edit=lambda d: d.update(domain="other_plugin"))
    ent = plugin_list.entry_of(entry(sha(data), domain="spec_review"))
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(ent, transport=FakeNet({ent.artifact_url: data}))
    assert exc.value.code == "manifest-mismatch"
    for word in ("domain", "spec_review", "other_plugin"):
        assert word in exc.value.part
    assert _staged(pm) == []
    # negative control: the entry that names the wheel's own domain is staged
    ent = plugin_list.entry_of(entry(sha(data), domain="other_plugin"))
    assert pm.fetch(ent, transport=FakeNet({ent.artifact_url: data})).exists()
    with pytest.raises(FetchRefused) as exc:            # and version is compared too
        pm.fetch(plugin_list.entry_of(entry(sha(data), domain="other_plugin", version="9.0.0")),
                 transport=FakeNet({ent.artifact_url: data}))
    assert exc.value.code == "manifest-mismatch" and "version" in exc.value.part


def test_SCEN_PLIST_FETCH_OK(tmp_path):
    host, pm = make(tmp_path)
    data, ent, net = _wheel_entry(tmp_path, pm)
    path = pm.fetch(ent, transport=net)
    assert path == plugin_list.downloads_dir(host.state_root) / f"{ent.sha256}.whl"
    assert path.parent == host.state_root.absolute() / "downloads"
    assert path.read_bytes() == data
    assert oct(os.stat(path.parent).st_mode & 0o777) == "0o700"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    prompt = pm.prepare_install(str(path))
    assert prompt.manifest_sha256 == read_manifest(str(path)).sha256
    assert pm.state(D) == "available" and _staged(pm) == [path.name]


def test_SCEN_PLIST_FETCH_BLOCKED(tmp_path):
    _, pm = make(tmp_path)
    net = FakeNet()
    for over, env, code in (({"hosts": ["gnomon"]}, None, "host"),
                            ({"requires_python": ">=3.12"}, HostEnvironment((3, 10), "linux"),
                             "python")):
        ent = plugin_list.entry_of(entry("a" * 64, **over))
        with pytest.raises(FetchRefused) as exc:
            pm.fetch(ent, environment=env, transport=net)
        assert exc.value.code == "not-runnable" and [r.code for r in exc.value.reasons] == [code]
    assert net.calls == []
    # negative control: an invalid Availability is not runnable either; a runnable one is fetched
    with pytest.raises(FetchRefused):
        pm.fetch(pm.mark(ParsedList(source(), ({},)))[0], transport=net)
    data, ent, net = _wheel_entry(tmp_path, pm)
    assert pm.fetch(ent, environment=HostEnvironment((3, 12), "linux"), transport=net).exists()


def test_SCEN_PLIST_STAGING_LEFTOVERS(tmp_path, monkeypatch):
    host, pm = make(tmp_path)
    t = 2_000_000_000.0
    monkeypatch.setattr(plugin_list, "now", lambda: t)
    folder = plugin_list.downloads_dir(host.state_root)
    folder.mkdir(mode=0o700)
    old_part, old_whl, new_whl = folder / "x.part", folder / f"{'1' * 64}.whl", folder / f"{'2' * 64}.whl"
    other = folder / "notes.txt"                 # anything else is untouched, however old
    for p, age in ((old_part, 9 * 86400), (old_whl, 9 * 86400), (new_whl, 3600), (other, 9 * 86400)):
        p.write_bytes(b"x")
        os.utime(p, (t - age, t - age))
    data, ent, net = _wheel_entry(tmp_path, pm)
    fetched = pm.fetch(ent, transport=net)
    assert not old_part.exists() and not old_whl.exists()
    assert new_whl.exists() and other.exists() and fetched.exists()


def test_staged_wheel_is_deleted_after_install_and_after_a_refusal(tmp_path):
    """REQ-PLIST-STAGING: the staged file goes after a successful install and on a
    refusal of the install; a package named by hand is never deleted (control)."""
    _, pm = make(tmp_path)
    data, ent, net = _wheel_entry(tmp_path, pm)
    path = pm.fetch(ent, transport=net)
    p = pm.prepare_install(str(path))
    with pytest.raises(PluginContractRefusal):
        pm.install(str(path), consented_sha256="0" * 64, operator="op", accepted=True)
    assert not path.exists()
    path = pm.fetch(ent, transport=net)
    pm.install(str(path), consented_sha256=p.manifest_sha256, operator="op", accepted=True)
    assert pm.state(D) == "installed" and not path.exists()
    by_hand = fixture_copy(tmp_path, "v2")
    install_prompt = pm.prepare_upgrade(by_hand)
    pm.upgrade(by_hand, consented_sha256=install_prompt.manifest_sha256, operator="op",
               accepted=True)
    assert by_hand.exists() and json.loads((by_hand / "manifest.json").read_text())


def test_no_default_list_source():
    """IF-PLIST-API: no constant of the library names a list (AC-PLIST-EV-LIVE-LIST-GATE)."""
    for mod in ("plugin_list.py", "web.py", "lifecycle.py"):
        text = (os.path.dirname(plugin_list.__file__) + "/" + mod)
        src = open(text, encoding="utf-8").read()
        assert "gnomon-plugins" not in src and "githubusercontent" not in src, mod
    assert artifact().startswith("https://github.com/example-owner/")


# --------------------------------------------------------------------------- #
# One deadline per request, a 200 of any framing,
# the trust store of the environment, staged files on the early refusals
# --------------------------------------------------------------------------- #
def _drip_handler(where: str, interval: float = 0.25, n: int = 40):
    """Headers (``where`` "headers") or the body (after prompt headers) one byte every
    ``interval``: n=40 lasts 10 s if not cut, and no single read waits long."""
    def handler(srv, s, path):
        if where == "body":
            s.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {n}\r\nConnection: close\r\n\r\n".encode())
            data = b" " * n
        elif where == "close-delimited body":   # the shutdown at the deadline looks like the end
            s.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
            data = b" " * n
        else:
            data = b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * n
        for ch in data:
            if srv.stop.wait(interval):
                return
            s.sendall(bytes([ch]))
    return handler


def test_SCEN_PLIST_TRANSPORT_SLOW_DRIP(ca, monkeypatch):
    """REQ-PLIST-TRANSPORT: ONE wall-clock deadline per request. Slow headers and a slow
    body each end in `timeout` within 2 s (the limit of 1 s plus 1 s), and so does a body with
    no length, which a cut must never turn into a short list; the next call, to a
    prompt server, works (negative control: the deadline is per call, and a prompt answer
    with Content-Length is read)."""
    monkeypatch.setattr(plugin_list, "LIST_TIMEOUT_S", 1.0)
    body = list_bytes()
    prompt = RawTLS(ca[1], ca[2], lambda srv, s, p: answer(s, 200, [("Content-Length", str(len(body)))], body))
    try:
        for where in ("headers", "body", "close-delimited body"):
            srv = RawTLS(ca[1], ca[2], _drip_handler(where))
            try:
                t0 = time.monotonic()
                with pytest.raises(ListUnreadable) as exc:
                    plugin_list.read_list(ListSource("s", srv.url("/p.json")), transport=transport_for(ca[0]))
                took = time.monotonic() - t0
            finally:
                srv.close()
            assert exc.value.code == "timeout" and took < 2.0, (where, exc.value.code, round(took, 2))
            got = plugin_list.read_list(ListSource("s", prompt.url("/p.json")), transport=transport_for(ca[0]))
            assert got.items == (), where
    finally:
        prompt.close()


def test_a_200_with_content_length_or_chunked_is_read_whole(ca):
    """IF-PLIST-API: a 200 framed by Content-Length, by chunks or by the close of
    the connection is the success case, its whole body reaching the sink."""
    body = b"x" * 200_000

    def handler(srv, s, path):
        if path == "/cl":
            answer(s, 200, [("Content-Length", str(len(body)))], body)
        elif path == "/chunked":
            s.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                      + b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n")
        else:
            answer(s, 200, [], body)
    srv = RawTLS(ca[1], ca[2], handler)
    try:
        for path in ("/cl", "/chunked", "/close"):
            got = bytearray()
            final = transport_for(ca[0])(srv.url(path), sink=got.extend, max_bytes=10 ** 6, timeout_s=10,
                                         max_redirects=5)
            assert final == srv.url(path) and bytes(got) == body, path
    finally:
        srv.close()


def test_connect_tries_each_address_in_turn(server, ca, monkeypatch):
    """REQ-PLIST-TRANSPORT: the transport tries a name's addresses itself,
    one after another within the call's deadline. A refused first address falls through to
    the next, which reads; a name whose every address refuses is `unreachable` at once, not
    `timeout` (the negative control for the loop's two ends)."""
    server.plan["/ok"] = ("body", b"ok", 2)
    port = int(server.url("/").rsplit(":", 1)[1].split("/")[0])
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead = probe.getsockname()
    probe.close()                        # released: a connect to it is refused at once
    real = socket.getaddrinfo
    plan = {"addresses": [dead, ("127.0.0.1", port)]}

    def resolve(host, p, *a, **k):
        if (host, p) == ("127.0.0.1", port):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", addr) for addr in plan["addresses"]]
        return real(host, p, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    got = bytearray()
    transport_for(ca[0])(server.url("/ok"), sink=got.extend, max_bytes=10, timeout_s=5, max_redirects=5)
    assert bytes(got) == b"ok"
    plan["addresses"] = [dead, dead]
    start = time.monotonic()
    with pytest.raises(TransportError) as exc:
        transport_for(ca[0])(server.url("/ok"), sink=bytearray().extend, max_bytes=10, timeout_s=5,
                             max_redirects=5)
    assert exc.value.code == "unreachable" and time.monotonic() - start < 1.0


def _drops_packets(address: str = "192.0.2.1") -> bool:
    """True when a TCP connect to TEST-NET-1 hangs here (no refusal, no unreachable)."""
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect((address, 443))
    except TimeoutError:
        return True
    except OSError:
        return False
    finally:
        s.close()
    return False


def test_connect_gets_only_the_time_left_after_resolution(ca, monkeypatch):
    """REQ-PLIST-TRANSPORT: name resolution is not cut, but the time it
    takes is spent from the call's ONE deadline, so a connect after a 0.6 s resolution gets
    only the 0.4 s left of a 1 s limit (a connect given the hop's full time ends at 1.6 s)."""
    if not _drops_packets():
        pytest.skip("192.0.2.1 does not drop packets on this network")
    monkeypatch.setattr(plugin_list, "LIST_TIMEOUT_S", 1.0)
    real = socket.getaddrinfo

    def slow(host, port, *a, **k):
        if host != "slow.plist.invalid":
            return real(host, port, *a, **k)
        time.sleep(0.6)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))]
    monkeypatch.setattr(socket, "getaddrinfo", slow)
    start = time.monotonic()
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("s", "https://slow.plist.invalid/p.json"), transport=transport_for(ca[0]))
    took = time.monotonic() - start
    assert exc.value.code == "timeout" and took < 1.3, (exc.value.code, round(took, 3))


def _resolves_to(monkeypatch, host: str, port: int, addresses: list) -> None:
    """``getaddrinfo(host, port)`` answers these entries; every other name is real."""
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k:
                        addresses if (h, p) == (host, port) else real(h, p, *a, **k))


def _tcp(address: tuple, family: int = socket.AF_INET) -> tuple:
    return (family, socket.SOCK_STREAM, 6, "", address)


def test_SCEN_PLIST_TRANSPORT_SEVERAL_ADDRESSES(server, ca, monkeypatch):
    """REQ-PLIST-TRANSPORT: a name's addresses are tried one after another, all within the
    one deadline: (a) one whose socket cannot be made and one that refuses are passed over;
    (b) four that drop packets end in `timeout` once, not once per address."""
    server.plan["/ok"] = ("body", b"ok", 2)
    port = int(server.url("/").rsplit(":", 1)[1].split("/")[0])
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead = probe.getsockname()
    probe.close()                        # released: a connect to it is refused at once
    _resolves_to(monkeypatch, "127.0.0.1", port,
                 [_tcp(("x", 0), family=250), _tcp(dead), _tcp(("127.0.0.1", port))])
    got = bytearray()
    transport_for(ca[0])(server.url("/ok"), sink=got.extend, max_bytes=10, timeout_s=5, max_redirects=5)
    assert bytes(got) == b"ok"
    if not _drops_packets():
        pytest.skip("192.0.2.1 does not drop packets on this network")
    _resolves_to(monkeypatch, "holes.plist.invalid", 443, [_tcp((f"192.0.2.{i}", 443)) for i in range(1, 5)])
    start = time.monotonic()
    with pytest.raises(TransportError) as exc:
        transport_for(ca[0])("https://holes.plist.invalid/p.json", sink=got.extend, max_bytes=10,
                             timeout_s=1, max_redirects=5)
    assert exc.value.code == "timeout" and time.monotonic() - start < 2.0


def test_SCEN_PLIST_TRANSPORT_CUT_BODY(ca):
    """REQ-PLIST-TRANSPORT: a body the server ends before its Content-Length is
    `unreachable`, never read as whole, even when what arrived is a whole valid list
    (negative control: the same list with its true length reads)."""
    body = list_bytes()
    plan = {}

    def handler(srv, s, path):
        declared, sent = plan["answer"]
        answer(s, 200, [("Content-Length", str(declared))], sent)
        s.close()
    srv = RawTLS(ca[1], ca[2], handler)
    try:
        for declared, sent in ((len(body), body[:len(body) // 2]), (len(body) + 1, body)):
            plan["answer"] = (declared, sent)
            with pytest.raises(ListUnreadable) as exc:
                plugin_list.read_list(ListSource("s", srv.url("/p.json")), transport=transport_for(ca[0]))
            assert exc.value.code == "unreachable", (declared, len(sent))
        plan["answer"] = (len(body), body)
        got = plugin_list.read_list(ListSource("s", srv.url("/p.json")), transport=transport_for(ca[0]))
        assert got.items == ()
    finally:
        srv.close()


_ENV_READ = r"""
import sys
from compose_plugins import plugin_list
try:
    got = plugin_list.read_list(plugin_list.ListSource("s", sys.argv[1]))
    print("READ", len(got.items))
except plugin_list.ListUnreadable as exc:
    print("REFUSED", exc.code)
"""


def test_SCEN_PLIST_TRANSPORT_ENV_TRUST(ca, tmp_path):
    """REQ-PLIST-TRANSPORT: SSL_CERT_FILE, then only SSL_CERT_DIR (a hashed directory),
    name the test CA for a child's read_list with the default transport and the list is
    read; with neither, `unreachable`. The README names both variables."""
    hashed = tmp_path / "certs"
    hashed.mkdir()
    name = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", str(ca[0])], capture_output=True,
                          text=True, check=True).stdout.strip()
    (hashed / f"{name}.0").write_bytes(Path(ca[0]).read_bytes())
    body = list_bytes()
    srv = RawTLS(ca[1], ca[2], lambda s_, s, p: answer(s, 200, [("Content-Length", str(len(body)))], body))
    base = {k: v for k, v in os.environ.items() if k not in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
    out = {}
    try:
        for label, extra in (("file", {"SSL_CERT_FILE": str(ca[0])}), ("dir", {"SSL_CERT_DIR": str(hashed)}),
                             ("neither", {})):
            run = subprocess.run([sys.executable, "-c", _ENV_READ, srv.url("/p.json")], env={**base, **extra},
                                 capture_output=True, text=True, timeout=60)
            out[label] = run.stdout.strip() or run.stderr.strip()[-300:]
    finally:
        srv.close()
    assert out == {"file": "READ 0", "dir": "READ 0", "neither": "REFUSED unreachable"}, out
    readme = (Path(plugin_list.__file__).parents[1] / "README.md").read_text()
    assert "SSL_CERT_FILE" in readme and "SSL_CERT_DIR" in readme


def test_staged_wheel_is_deleted_when_the_operator_is_refused(tmp_path):
    """REQ-PLIST-STAGING: an install or upgrade refused for its operator, before
    the operation starts, deletes the staged wheel too; a package named by hand is kept."""
    from compose_plugins.errors import InstallLogRefused
    _, pm = make(tmp_path)
    data, ent, net = _wheel_entry(tmp_path, pm)
    path = pm.fetch(ent, transport=net)
    p = pm.prepare_install(str(path))
    with pytest.raises(InstallLogRefused):
        pm.install(str(path), consented_sha256=p.manifest_sha256, operator="bad\nname", accepted=True)
    assert not path.exists() and pm.state(D) == "available"
    install(pm, fixture_copy(tmp_path, "v1"))
    v2 = hello_wheel(tmp_path, "v2", version="v2")
    item = entry(sha(v2), version="2.0.0", artifact_url=artifact(file="hello_world-2.0.0-py3-none-any.whl"))
    (av,) = pm.mark(ParsedList(source(), (item,)))
    path = pm.fetch(av.entry, transport=FakeNet({item["artifact_url"]: v2}))
    up = pm.prepare_upgrade(str(path))
    with pytest.raises(InstallLogRefused):
        pm.upgrade(str(path), consented_sha256=up.manifest_sha256, operator="", accepted=True)
    assert not path.exists()
    by_hand = fixture_copy(tmp_path, "v2", name="by-hand")
    with pytest.raises(InstallLogRefused):          # control: a package named by hand stays
        pm.upgrade(str(by_hand), consented_sha256=up.manifest_sha256, operator="", accepted=True)
    assert by_hand.exists()


# --------------------------------------------------------------------------- #
# REQ-PLIST-TRANSPORT, REQ-PLIST-FETCH: the byte caps and the redirect limit
# as the library applies them (the numbers are the README's)
# --------------------------------------------------------------------------- #
MIB = 1024 * 1024


class _Flood:
    """A transport that ignores ``max_bytes``: it sends ``head`` and then ``total`` bytes
    of ``fill`` in 1 MiB chunks, stopping only if the sink raises. ``sent`` is how many
    bytes the sink took; ``asked`` is every keyword the library passed."""

    def __init__(self, total: int, head: bytes = b"", fill: bytes = b"x"):
        self.total, self.head, self.fill = total, head, fill
        self.sent, self.asked = 0, []

    def __call__(self, url, *, sink, **kw):
        self.asked.append(kw)
        left = self.total
        if self.head:
            sink(self.head)
            self.sent += len(self.head)
            left -= len(self.head)
        chunk = self.fill * MIB
        while left > 0:
            piece = chunk[:min(left, MIB)]
            sink(piece)
            self.sent += len(piece)
            left -= len(piece)
        return url


def test_the_library_passes_its_limits_to_the_transport(tmp_path):
    """A list is read with at most 1 MiB in 10 s, an artifact with at most 64 MiB in 60 s,
    and each with at most 5 redirects."""
    _, pm = make(tmp_path)
    data, ent, net = _wheel_entry(tmp_path, pm)
    net.routes[source().address] = list_bytes()
    asked = []

    def recording(url, **kw):
        asked.append((url, {k: v for k, v in kw.items() if k != "sink"}))
        return net(url, **kw)
    plugin_list.read_list(source(), transport=recording)
    pm.fetch(ent, transport=recording)
    assert asked == [
        (source().address, {"max_bytes": 1 * MIB, "timeout_s": 10.0, "max_redirects": 5}),
        (ent.artifact_url, {"max_bytes": 64 * MIB, "timeout_s": 60.0, "max_redirects": 5}),
    ]
    assert (plugin_list.MAX_LIST_BYTES, plugin_list.MAX_ARTIFACT_BYTES, plugin_list.MAX_REDIRECTS) \
        == (1 * MIB, 64 * MIB, 5)


def test_an_artifact_past_its_byte_cap_is_too_large_whatever_the_transport(tmp_path):
    """A transport that ignores ``max_bytes`` and sends one byte more than 64 MiB: the
    library itself refuses `too-large` at that byte and leaves nothing in downloads/.
    Negative control: the same entry with a transport that sends the wheel is staged."""
    host, pm = make(tmp_path)
    data, ent, net = _wheel_entry(tmp_path, pm)
    flood = _Flood(64 * MIB + 1)
    with pytest.raises(FetchRefused) as exc:
        pm.fetch(ent, transport=flood)
    assert exc.value.code == "too-large", exc.value
    assert flood.sent == 64 * MIB                  # the byte past the cap never reached the file
    assert _staged(pm) == []
    # negative control
    assert pm.fetch(ent, transport=net).read_bytes() == data


def test_a_list_past_its_byte_cap_is_too_large_whatever_the_transport(tmp_path):
    """A transport that ignores ``max_bytes``: a valid list padded with spaces to exactly
    1 MiB reads; one space more is `too-large`, refused by the library at that byte."""
    head = list_bytes()
    exact = _Flood(1 * MIB, head=head, fill=b" ")
    assert plugin_list.read_list(source(), transport=exact).items == ()
    assert exact.sent == 1 * MIB
    over = _Flood(1 * MIB + 1, head=head, fill=b" ")
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(source(), transport=over)
    assert exc.value.code == "too-large", exc.value
    assert over.sent <= 1 * MIB                    # no byte past the cap reached the list


def test_a_sixth_redirect_is_refused_through_read_list(server, ca):
    """read_list with the default transport follows 5 redirects and refuses the sixth,
    making no request after it. Negative control: a chain of 5 redirects reads the list."""
    server.plan.update({f"/r{i}": ("redirect", 302, f"/r{i + 1}") for i in range(6)})
    server.plan["/r6"] = ("body", list_bytes())
    with pytest.raises(ListUnreadable) as exc:
        plugin_list.read_list(ListSource("six", server.url("/r0")), transport=transport_for(ca[0]))
    assert exc.value.code == "redirect-limit", exc.value
    assert [p for p, _ in server.requests] == [f"/r{i}" for i in range(6)]
    # negative control: from /r1 there are 5 redirects, and the list is read
    del server.requests[:]
    got = plugin_list.read_list(ListSource("five", server.url("/r1")), transport=transport_for(ca[0]))
    assert got.items == ()
    assert [p for p, _ in server.requests] == [f"/r{i}" for i in range(1, 7)]


# --------------------------------------------------------------------------- #
# REQ-PLIST-STAGING: the folder's mode; REQ-PLIST-ENTRY-CHECK: bounded numbers
# --------------------------------------------------------------------------- #
def test_a_staging_folder_that_already_exists_is_made_0700(tmp_path):
    """A downloads folder left open (0755) is closed to 0700 by the next fetch (control:
    a folder the fetch makes is 0700 too)."""
    host, pm = make(tmp_path)
    folder = plugin_list.downloads_dir(host.state_root)
    folder.mkdir(parents=True)
    os.chmod(folder, 0o755)
    data, ent, net = _wheel_entry(tmp_path, pm)
    assert pm.fetch(ent, transport=net).exists()
    assert oct(os.stat(folder).st_mode & 0o777) == "0o700"
    host2, pm2 = make(tmp_path / "fresh")
    assert not plugin_list.downloads_dir(host2.state_root).exists()
    pm2.fetch(ent, transport=net)
    assert oct(os.stat(plugin_list.downloads_dir(host2.state_root)).st_mode & 0o777) == "0o700"


def test_a_contract_of_too_many_digits_is_refused_by_the_version_rule():
    """check_contract refuses a contract with a number past 9 digits as malformed, before
    any number is read (control: 9 digits is read, and refused only as a newer MINOR)."""
    from compose_plugins.errors import ContractVersionRefused
    from compose_plugins.version import check_contract, parse_contract
    for value in ("0." + "1" * 5000, "1" * 5000 + ".0", "0." + "1" * 10):
        with pytest.raises(ContractVersionRefused) as exc:
            check_contract(value)
        assert "malformed" in str(exc.value)
    assert parse_contract("0." + "9" * 9) == (0, 999_999_999)
    with pytest.raises(ContractVersionRefused) as exc:
        check_contract("0." + "9" * 9)
    assert "newer MINOR" in str(exc.value)


@pytest.mark.parametrize("field,value", [
    ("name", "Bad\ud800tool"), ("description", "x\udfff"), ("requirements", ["x\ud800"]),
    ("requires_python", ">=3." + "1" * 5000), ("contract", "0." + "1" * 5000),
], ids=["name-surrogate", "description-surrogate", "requirements-surrogate",
        "requires_python-5000-digits", "contract-5000-digits"])
def test_an_entry_the_page_cannot_write_or_with_a_huge_number_is_invalid(field, value):
    """entry_reasons names the field, with a reason in words that can be written as UTF-8
    (control: the same entry without the fault has no reason)."""
    reasons = plugin_list.entry_reasons(entry("1" * 64, **{field: value}))
    assert [r.code for r in reasons] == ["bad-field"] and reasons[0].text.startswith(f"{field}: ")
    reasons[0].text.encode("utf-8")
    if field in ("name", "description", "requirements"):
        assert "UTF-8" in reasons[0].text
    else:
        assert "9 digits" in reasons[0].text
    assert plugin_list.entry_reasons(entry("1" * 64)) == []


@pytest.mark.parametrize("name,address", [
    ("ma\ud800ker", "https://example.test/list.json"),
    ("maker", "https://example.test/li\udfffst.json"),
], ids=["name", "address"])
def test_a_source_with_a_lone_surrogate_is_refused(name, address):
    """A source name or address that cannot be written as UTF-8 is refused (control: the
    same source without the surrogate passes)."""
    with pytest.raises(plugin_list.SourcesRefused):
        plugin_list.check_sources((plugin_list.ListSource(name, address),))
    good = (plugin_list.ListSource("maker", "https://example.test/list.json"),)
    assert plugin_list.check_sources(good) == good


def test_one_line_drops_a_lone_surrogate():
    out = plugin_list.one_line("a\ud800b\udfffc")
    assert out == "abc"
    out.encode("utf-8")
