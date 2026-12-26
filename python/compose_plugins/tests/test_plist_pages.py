"""Spec 102 ([SPEC:CXC-PLIST]): the list section of the Plugin Manager's pages, its two
routes, the source configuration and the style setting. One test per scenario, named
for it; each refusal has a negative control beside it. Every list and artifact is
served by a FakeNet (the injectable transport); nothing here leaves the process.

The scenarios that name ``spec_review`` use ``hello_world`` where the consent screen
must be reached, since the hello_world v1 wheel is the package the spec's tests are on."""
from __future__ import annotations

import html
import io
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

from compose_plugins import plugin_list
from compose_plugins.errors import PluginContractRefusal
from compose_plugins.package import read_manifest
from compose_plugins.plugin_list import Entry, FetchRefused, HostEnvironment, ListSource, TransportError
from compose_plugins.web import PluginManagerApp, make_app
from plist_golden import render
from plist_helpers import (
    FakeNet, RawTLS, articles, artifact, entry, fields_of, hello_wheel, list_bytes, make_ca, sha, source,
    transport_for,
)
from v02_helpers import consent_lines, log_lines, wsgi
from wave2_helpers import fixture_copy, install, make

D = "hello_world"
GOLDEN = Path(__file__).resolve().parent / "data" / "plist_golden" / "pages-no-sources.json"


def _app(tmp_path, sources, routes=None, **kw):
    """(host, manager, app, net): an app over ``sources`` whose transport is a FakeNet."""
    host, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    net = FakeNet(routes)
    return host, pm, make_app(pm, list_sources=sources, list_transport=net, **kw), net


def _served(tmp_path, name="w", **over):
    """(wheel bytes, entry object) of a hello_world v1 wheel."""
    data = hello_wheel(tmp_path, name)
    return data, entry(sha(data), **over)


def _staged(host) -> list:
    folder = plugin_list.downloads_dir(host.state_root)
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _count(page: str, cls: str) -> int:
    return len(re.findall(rf'class="{cls}"', page))


def _post_fetch(app, prefix="", **form):
    return wsgi(app, prefix, "/list/fetch", "POST", form)


# --------------------------------------------------------------------------- #
# The opt-in: no source, the pages of 0.6.0
# --------------------------------------------------------------------------- #
def test_no_sources_gives_the_pages_of_0_6_0_byte_for_byte(tmp_path):
    golden = json.loads(GOLDEN.read_text())
    makers = {"make_app": make_app, "empty tuple": lambda pm: make_app(pm, list_sources=()),
              "the class": PluginManagerApp}
    for label, maker in makers.items():
        got = json.loads(json.dumps(render(tmp_path / label.replace(" ", "-"), maker)))
        assert got.keys() == golden.keys()
        for page in golden:
            assert got[page] == golden[page], (label, page)
    # negative control: the comparison sees a host that passes a source
    got = render(tmp_path / "with", lambda pm: make_app(pm, list_sources=(source(),),
                                                        list_transport=FakeNet()))
    assert got["index"] != golden["index"] and 'class="pm-list-missing"' in got["index"][2]


# --------------------------------------------------------------------------- #
# INV-PLIST-INSTALL-PATH
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_INSTALL_PATH(tmp_path):
    data, item = _served(tmp_path)
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "", "/")
    files = ("installs.json", "installs.jsonl", "consent.jsonl")

    def state():
        return {f: (host.state_root / f).read_bytes() if (host.state_root / f).exists() else None
                for f in files}
    before, tree = state(), {p for p in host.state_root.rglob("*")}
    st, _, page = _post_fetch(app, source="maker", domain=D)
    assert st == "200 OK" and "manifest_sha256" in page and ">Accept<" in page
    assert state() == before and pm.state(D) == "available"
    new = {p for p in host.state_root.rglob("*")} - tree
    assert new == {plugin_list.downloads_dir(host.state_root),
                   plugin_list.downloads_dir(host.state_root) / f"{item['sha256']}.whl"}


# --------------------------------------------------------------------------- #
# REQ-PLIST-SOURCES
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_SOURCES_TWO_OFFER_ONE_DOMAIN(tmp_path):
    maker_data, maker_item = _served(tmp_path, "maker", repository="example-owner/maker-plugins",
                                     artifact_url=artifact("example-owner/maker-plugins"))
    other_data = hello_wheel(tmp_path, "other", edit=lambda d: d.update(description="Other's build."))
    other_item = entry(sha(other_data), repository="example-other/other-plugins",
                       artifact_url=artifact("example-other/other-plugins"))
    maker, other = source("maker"), source("other")
    host, pm, app, net = _app(tmp_path, (maker, other), {
        maker.address: list_bytes(maker_item), other.address: list_bytes(other_item),
        maker_item["artifact_url"]: maker_data, other_item["artifact_url"]: other_data})
    _, _, page = wsgi(app, "", "/")
    arts = articles(page)
    assert len(arts) == 2 and all(f">{'Hello World'}<" in a and "review install" in a for a in arts)
    assert ['class="pm-source-label">maker<' in arts[0], 'class="pm-source-label">other<' in arts[1]] == [True, True]
    st, _, screen = _post_fetch(app, source="other", domain=D)
    assert st == "200 OK"
    assert net.count(other_item["artifact_url"]) == 1 and net.count(maker_item["artifact_url"]) == 0
    assert _staged(host) == [f"{other_item['sha256']}.whl"]
    staged = plugin_list.downloads_dir(host.state_root) / f"{other_item['sha256']}.whl"
    assert f"manifest_sha256 {read_manifest(str(staged)).sha256}" in screen
    assert pm.state(D) == "available"


def test_SCEN_PLIST_SOURCES_ONE_UNREADABLE(tmp_path):
    a, b, c = source("a"), source("b"), source("c")
    good = list_bytes(entry("0" * 64))
    host, pm, app, net = _app(tmp_path, (a, b, c), {
        a.address: good, b.address: TransportError("unreachable", b.address), c.address: good})
    results = pm.available((a, b, c), transport=net)
    assert [r.error.code if r.error else None for r in results] == [None, "unreachable", None]
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK"
    assert [re.search(r'pm-source-label">(\w)<', x).group(1) for x in articles(page)] == ["a", "c"]
    assert _count(page, "pm-list-missing") == 1
    (line,) = re.findall(r'class="pm-list-missing">([^<]*)<', page)
    assert html.unescape(line).startswith('The list "b" could not be read: unreachable: ')


# --------------------------------------------------------------------------- #
# REQ-PLIST-CONFIGURE
# --------------------------------------------------------------------------- #
def _sections(page: str) -> list:
    return re.findall(r'class="pm-source-name">([^<]*)<', page)


def test_SCEN_PLIST_CONFIGURE_RELOAD(tmp_path):
    maker, other = source("maker"), source("other")
    settings = {"sources": (maker,)}
    host, pm, app, net = _app(tmp_path, lambda: settings["sources"], {
        maker.address: list_bytes(entry("1" * 64)), other.address: list_bytes(entry("2" * 64))})
    assert _sections(wsgi(app, "", "/")[2]) == ["maker"]
    settings["sources"] = (maker, other)
    assert _sections(wsgi(app, "", "/")[2]) == ["maker", "other"]
    settings["sources"] = (other, maker)
    assert _sections(wsgi(app, "", "/")[2]) == ["other", "maker"]
    assert (net.count(maker.address), net.count(other.address)) == (1, 1)


def test_SCEN_PLIST_CONFIGURE_REMOVED(tmp_path):
    maker, other = source("maker"), source("other")
    data, item = _served(tmp_path)
    settings = {"sources": (maker, other)}
    host, pm, app, net = _app(tmp_path, lambda: settings["sources"], {
        maker.address: list_bytes(entry("1" * 64, domain="maker_tool")),
        other.address: list_bytes(item), item["artifact_url"]: data})
    first = wsgi(app, "", "/")[2]
    assert "review install" in articles(first)[1]
    settings["sources"] = (maker,)
    second = wsgi(app, "", "/")[2]
    assert _sections(second) == ["maker"] and len(articles(second)) == 1
    assert articles(second)[0] == articles(first)[0] and 'class="pm-list-missing"' not in second
    st, _, _ = _post_fetch(app, source="other", domain=D)
    assert st == "404 Not Found" and net.count(item["artifact_url"]) == 0
    settings["sources"] = (other,)
    assert _sections(wsgi(app, "", "/")[2]) == ["other"] and net.count(other.address) == 2


def test_SCEN_PLIST_CONFIGURE_INVALID_SET(tmp_path):
    settings = {"sources": (source("maker"), ListSource("maker", "https://other.invalid/p.json"))}
    host, pm, app, net = _app(tmp_path, lambda: settings["sources"],
                              {source("maker").address: list_bytes(), source("other").address: list_bytes()})
    install(pm, fixture_copy(tmp_path, "v1"))
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK" and f"/plugin/{D}'>{D}</a>" in page
    assert 'class="pm-available"' not in page and _count(page, "pm-list-missing") == 1
    (line,) = re.findall(r'class="pm-list-missing">([^<]*)<', page)
    assert html.unescape(line).startswith('The list "sources" could not be read: bad-sources: ')
    assert net.calls == []
    settings["sources"] = (source("maker"), source("other"))         # the negative control
    assert _sections(wsgi(app, "", "/")[2]) == ["maker", "other"]


def test_negative_controls_make_app_arguments(tmp_path):
    """An invalid tuple, a list, or a bad style_url refuses make_app, naming it; valid ones make it."""
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    for kw, word in (({"list_sources": (source(), source())}, "list_sources"),
                     ({"list_sources": [source()]}, "list_sources"),
                     ({"list_sources": (ListSource("x", "http://a.invalid/p"),)}, "list_sources"),
                     ({"style_url": "//evil.invalid/x.css"}, "style_url"),
                     ({"style_url": "http://a.invalid/x.css"}, "style_url"),
                     ({"style_url": "/a b.css"}, "style_url")):
        with pytest.raises(PluginContractRefusal) as exc:
            make_app(pm, **kw)
        assert str(exc.value).startswith(f"{word} REFUSED"), kw
    for kw in ({"list_sources": (source(),)}, {"list_sources": lambda: ()},
               {"style_url": "https://a.invalid/x.css"}, {"style_url": "/x.css"}):
        assert isinstance(make_app(pm, **kw), PluginManagerApp)


# --------------------------------------------------------------------------- #
# REQ-PLIST-FETCH (the page half and the hand-made half)
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_FETCH_OTHER_HOST(tmp_path):
    repo = "BurnettZone/gnomon-plugins"       # the scenario's words; no address of it is read
    urls = {"a_tool": "https://github.com/someone-else/tool/releases/download/v1/x.whl",
            "b_tool": "https://example.invalid/x.whl",
            "c_tool": f"https://github.com/{repo}/releases/download/../../other/repo/releases/download/v1/x.whl",
            "d_tool": f"https://github.com/{repo}/releases/download/v1%2F..%2Fv2/x.whl",
            "e_tool": "https://github.com/burnettzone/GNOMON-PLUGINS/releases/download/v1/x.whl"}
    items = [entry("a" * 64, domain=d, repository=repo, artifact_url=u) for d, u in urls.items()]
    host, pm, app, net = _app(tmp_path, (source(),), {source().address: list_bytes(*items)})
    arts = articles(wsgi(app, "", "/")[2])
    for art in arts[:4]:
        assert "pm-entry-invalid" in art and "review install" not in art
        assert re.findall(r'pm-reason-([a-z-]+)">', art) == ["bad-field"] and "artifact_url" in art
    assert "pm-entry-runnable" in arts[4] and "review install" in arts[4]
    for d in ("b_tool", "c_tool"):
        fields = dict(items[list(urls).index(d)], hosts=("testhost",), requirements=())
        with pytest.raises(FetchRefused) as exc:
            pm.fetch(Entry(**fields), transport=net)
        assert exc.value.code == "artifact-host"
    assert net.calls == [source().address]       # the list only: no artifact address was asked for


# --------------------------------------------------------------------------- #
# REQ-PLIST-PAGE-ENTRIES, REQ-PLIST-PAGE-MISSING
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_PAGE_ENTRIES_BLOCKED_SHOWN(tmp_path):
    items = [entry("1" * 64), entry("2" * 64, domain="py_tool", requires_python=">=3.12"),
             entry("3" * 64, domain=None)]
    host, pm, app, net = _app(tmp_path, (source(),), {source().address: list_bytes(*items)},
                              list_environment=HostEnvironment((3, 10), "linux"))
    page = wsgi(app, "", "/")[2]
    one, two, three = articles(page)
    assert "pm-entry-runnable" in one and "can run here" in one
    assert "pm-entry-blocked" in two and ">cannot run here<" in two
    assert re.findall(r'pm-reason-([a-z-]+)">', two) == ["python"]
    assert '<h3 class="pm-name">entry 3</h3>' in three and "pm-entry-invalid" in three
    assert ">entry not valid<" in three and re.findall(r'pm-reason-([a-z-]+)">', three) == ["missing-field"]
    assert "domain is missing" in three
    assert ["review install" in a for a in (one, two, three)] == [True, False, False]
    order = [one.index(f'class="{c}"') for c in ("pm-name", "pm-state", "pm-description", "pm-fields")]
    assert order == sorted(order)
    assert "artifact_url" not in one and "github.com" not in one        # not shown


def test_SCEN_PLIST_PAGE_ENTRIES_ESCAPED(tmp_path):
    item = entry("1" * 64, name="<script>alert(1)</script>", description='Tom & Jerry say "hi"')
    host, pm, app, net = _app(tmp_path, (ListSource("<b>src</b>", source().address),),
                              {source().address: list_bytes(item)})
    page = wsgi(app, "", "/")[2]
    assert "<script" not in page and "<b>src" not in page and 'say "hi"' not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "Tom &amp; Jerry say &quot;hi&quot;" in page and "&lt;b&gt;src&lt;/b&gt;" in page


def test_SCEN_PLIST_PAGE_MISSING_UNREACHABLE(tmp_path, monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(plugin_list, "now", lambda: clock["t"])
    host, pm, app, net = _app(tmp_path, (source(),), {source().address: ConnectionRefusedError()})
    install(pm, fixture_copy(tmp_path, "v1"))
    for step in (0, 5):
        clock["t"] += step
        st, _, page = wsgi(app, "", "/")
        assert st == "200 OK" and f"/plugin/{D}'>{D}</a>" in page
        (line,) = re.findall(r'class="pm-list-missing">([^<]*)<', page)
        assert html.unescape(line).startswith('The list "maker" could not be read: unreachable: ')
        assert html.unescape(line).startswith(
            'The list "maker" could not be read: unreachable: ConnectionRefusedError (')
        assert "Traceback" not in page and len(line) <= 200
    assert net.count(source().address) == 1
    clock["t"] += plugin_list.LIST_FAILURE_TTL_S          # negative control: read again after the TTL
    wsgi(app, "", "/")
    assert net.count(source().address) == 2


# --------------------------------------------------------------------------- #
# REQ-PLIST-PAGE-FLOW
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_PAGE_FLOW_FETCH_FIELDS(tmp_path):
    data, item = _served(tmp_path)
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "", "/")
    st, _, screen = _post_fetch(app, source="maker", domain=D, artifact_url="https://evil.invalid/x.whl",
                                sha256="f" * 64)
    assert st == "200 OK" and net.calls == [source().address, item["artifact_url"]]
    assert not any("evil.invalid" in u for u in net.calls)
    assert fields_of(screen, "source") == [str(plugin_list.downloads_dir(host.state_root)
                                               / f"{item['sha256']}.whl")] * 2


def test_SCEN_PLIST_PAGE_FLOW_ENVIRONMENT(tmp_path, monkeypatch):
    def no_default(**kw):
        raise AssertionError("the default transport was used")
    monkeypatch.setattr(plugin_list, "https_transport", no_default)
    data, item = _served(tmp_path, requires_python=">=99.0")       # no process runs Python 99
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data},
                              list_environment=HostEnvironment((99, 0), "linux"))
    (art,) = articles(wsgi(app, "", "/")[2])
    assert "can run here" in art and "review install" in art
    st, _, screen = _post_fetch(app, source="maker", domain=D)
    assert st == "200 OK" and ">Accept<" in screen and "not-runnable" not in screen
    assert net.calls == [source().address, item["artifact_url"]]
    # negative control: without the app's environment the same entry is blocked
    (av,) = pm.mark(plugin_list.ParsedList(source(), (item,)))
    assert av.status == "blocked" and [r.code for r in av.reasons] == ["python"]


def test_SCEN_PLIST_PAGE_FLOW_CSRF(tmp_path):
    data, item = _served(tmp_path)
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "", "/")
    body = urlencode({"source": "maker", "domain": D}).encode()      # no csrf field at all
    environ = {"REQUEST_METHOD": "POST", "SCRIPT_NAME": "", "PATH_INFO": "/list/fetch",
               "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body), "_ident": "op",
               "wsgi.url_scheme": "http", "HTTP_HOST": "127.0.0.1:8080"}
    seen = []
    b"".join(app(environ, lambda status, headers: seen.append(status)))
    assert seen == ["403 Forbidden"]
    st, _, page = wsgi(app, "", "/list/fetch", "POST", {"source": "maker", "domain": D, "csrf": "wrong"})
    assert st == "403 Forbidden" and "CSRF" in page
    assert net.count(item["artifact_url"]) == 0 and _staged(host) == []
    assert wsgi(app, "", "/list/reload", "POST", {"csrf": "wrong"})[0] == "403 Forbidden"
    assert _post_fetch(app, source="maker", domain=D)[0] == "200 OK"     # negative control


def test_SCEN_PLIST_PAGE_FLOW_ACCEPT(tmp_path):
    data, item = _served(tmp_path)
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "/plugin-manager", "/")
    st, _, screen = _post_fetch(app, "/plugin-manager", source="maker", domain=D)
    (src,), (digest,) = set(fields_of(screen, "source")), set(fields_of(screen, "sha256"))
    st, hd, _ = wsgi(app, "/plugin-manager", "/install/decide", "POST",
                     {"source": src, "sha256": digest, "decision": "accept"})
    assert st == "303 See Other" and hd["Location"] == "/plugin-manager/"
    assert pm.state(D) == "installed" and not Path(src).exists()
    assert [c["decision"] for c in consent_lines(pm)] == ["granted"]
    assert [x["event"] for x in log_lines(pm)] == ["install"]
    (art,) = articles(wsgi(app, "/plugin-manager", "/")[2])
    assert "installed 1.0.0" in art and "pm-entry-installed" in art and "review" not in art
    assert net.count(source().address) == 1                       # inside the cache's time
    assert _post_fetch(app, source="maker", domain=D)[0] == "409 Conflict"   # same version


def test_list_reload_forgets_the_lists(tmp_path):
    """REQ-PLIST-PAGE-FLOW: reload is a 303 to the index, and the next index reads again."""
    host, pm, app, net = _app(tmp_path, (source(),), {source().address: list_bytes()})
    wsgi(app, "/pm", "/")
    st, hd, _ = wsgi(app, "/pm", "/list/reload", "POST")
    assert st == "303 See Other" and hd["Location"] == "/pm/"
    wsgi(app, "/pm", "/")
    assert net.count(source().address) == 2
    assert _post_fetch(app, source="maker", domain="nothing_here")[0] == "404 Not Found"
    assert wsgi(app, "", "/list/other", "POST")[0] == "404 Not Found"


# --------------------------------------------------------------------------- #
# REQ-PLIST-UPGRADE
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_UPGRADE_BUTTON(tmp_path):
    v2 = hello_wheel(tmp_path, "v2", version="v2")
    item = entry(sha(v2), version="2.0.0", artifact_url=artifact(file="hello_world-2.0.0-py3-none-any.whl"))
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: v2})
    install(pm, fixture_copy(tmp_path, "v1"))
    (art,) = articles(wsgi(app, "", "/")[2])
    assert "installed 1.0.0" in art and "review upgrade" in art and "review install" not in art
    st, _, screen = _post_fetch(app, "/pm", source="maker", domain=D)
    assert st == "200 OK" and f"action='/pm/plugin/{D}/upgrade/decide'" in screen
    assert pm.record(D)["version"] == "1.0.0"
    # at list version 1.0.0 there is no button, and a fetch is refused
    net.routes[source().address] = list_bytes(entry(sha(v2)))
    wsgi(app, "", "/list/reload", "POST")
    (art,) = articles(wsgi(app, "", "/")[2])
    assert "installed 1.0.0" in art and "review" not in art
    assert _post_fetch(app, source="maker", domain=D)[0] == "409 Conflict"
    # with 1.0.0 disabled and the list at 2.0.0, `installed 1.0.0` and no button
    net.routes[source().address] = list_bytes(item)
    wsgi(app, "", "/list/reload", "POST")
    pm.enable(D, operator="op")
    assert "review upgrade" in articles(wsgi(app, "", "/")[2])[0]       # control: enabled
    pm.disable(D, operator="op")
    (art,) = articles(wsgi(app, "", "/")[2])
    assert "installed 1.0.0" in art and "review" not in art
    asked, before = len(net.calls), _staged(host)
    assert _post_fetch(app, source="maker", domain=D)[0] == "409 Conflict"
    assert len(net.calls) == asked and _staged(host) == before and pm.state(D) == "disabled"


# --------------------------------------------------------------------------- #
# REQ-PLIST-PAGE-PREFIX, REQ-PLIST-PAGE-STYLE
# --------------------------------------------------------------------------- #
def _crawl(app, prefix: str, requests) -> list:
    out = []
    for method, path, form in requests:
        out.append(wsgi(app, prefix, path, method, form))
    return out


def test_SCEN_PLIST_PAGE_PREFIX_CRAWL(tmp_path):
    p = "/plugin-manager"
    data, item = _served(tmp_path)
    blocked = entry("2" * 64, domain="far_tool", hosts=["gnomon"])
    style = "/static/gnomon-pm.css"
    host, pm, app, net = _app(tmp_path, (source(), source("down")), {
        source().address: list_bytes(item, blocked), item["artifact_url"]: data}, style_url=style)
    got = _crawl(app, p, [("GET", "/", None), ("POST", "/list/fetch", {"source": "maker", "domain": D}),
                          ("GET", "/nope", None), ("POST", "/list/fetch", {"source": "maker", "domain": "far_tool"}),
                          ("POST", "/list/fetch", {"csrf": "wrong"}), ("POST", "/list/reload", None)])
    assert [g[0][:3] for g in got] == ["200", "200", "404", "409", "403", "303"]
    assert 'class="pm-list-missing"' in got[0][2] and "class=\"pm-entry" in got[0][2]   # with a list, and one missing
    links = []
    for st, hd, body in got:
        links += re.findall(r"(?:href|action)=['\"]([^'\"]*)", body) + [hd.get("Location", "#")]
        assert not {"X-Frame-Options", "Content-Security-Policy"} & set(hd)
        for bad in ("target=", "<base", "http-equiv", "<script"):
            assert bad not in body, bad
    others = [u for u in links if not (u.startswith(p + "/") or u.startswith("#"))]
    assert others and set(others) == {style}
    # negative control: the same crawl of an app at the root sees links that leave the prefix
    root = _crawl(app, "", [("GET", "/", None)])[0][2]
    assert any(u.startswith("/") and not u.startswith(p) for u in re.findall(r"href='([^']*)'", root))


def test_SCEN_PLIST_PAGE_STYLE_SETTING(tmp_path):
    host, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    page = wsgi(make_app(pm, style_url="/static/gnomon-pm.css"), "", "/")[2]
    link = '<link rel="stylesheet" href="/static/gnomon-pm.css">'
    assert "<style>" in page and link in page and page.index("<style>") < page.index(link)
    assert '<body class="pm">' in page and "--pm-bg" in page and "prefers-color-scheme: dark" in page
    with pytest.raises(PluginContractRefusal) as exc:
        make_app(pm, style_url='x" onload="')
    assert "style_url" in str(exc.value)
    # negative control: without style_url and sources there is no style and no link
    assert "<style>" not in wsgi(make_app(pm), "", "/")[2]


def test_readme_lists_every_class_name_and_code():
    """IF-PLIST-PAGES: the class names and the codes are listed in the README."""
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    names = ["pm", "pm-installed", "pm-available", "pm-list-missing", "pm-entry", "pm-entry-runnable",
             "pm-entry-blocked", "pm-entry-invalid", "pm-entry-installed", "pm-name", "pm-source",
             "pm-source-name", "pm-source-label", "pm-state", "pm-description", "pm-fields",
             "pm-field-<field>", "pm-reasons", "pm-reason", "pm-reason-<code>", "pm-fetch"]
    codes = list(plugin_list.TRANSPORT_CODES) + [
        "not-json", "bad-shape", "list-version", "not-runnable", "artifact-host", "sha-mismatch",
        "manifest-mismatch", "not-a-wheel", "bad-sources", "missing-field", "bad-field",
        "unknown-field", "duplicate", "contract", "python", "platform", "host", "requirements"]
    props = ["--pm-bg", "--pm-fg", "--pm-muted", "--pm-border", "--pm-accent", "--pm-warn", "--pm-font"]
    for word in names + codes + props:
        assert f"`{word}`" in readme, word
    from compose_plugins import web
    for prop in props:
        assert f"{prop}:" in web.PM_STYLE, prop


# --------------------------------------------------------------------------- #
# Staging, the missing list and two index requests at once
# --------------------------------------------------------------------------- #
def test_SCEN_PLIST_STAGING_WARNING_UNTICKED(tmp_path):
    """REQ-PLIST-STAGING: an accept refused for an unticked required warning answers 409
    with the same consent screen and keeps the staged wheel; the accept with the tick
    installs from that wheel and deletes it."""
    warning = {"id": "heads-up", "title": "Heads up", "text": "Take care with this one."}

    def edit(d):
        d["contract"], d["warnings"] = "0.3", [warning]
    data = hello_wheel(tmp_path, "warn", edit=edit)
    item = entry(sha(data), contract="0.3")
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "", "/")
    st, _, screen = _post_fetch(app, source="maker", domain=D)
    assert st == "200 OK" and "plugin:heads-up" in screen
    (src,) = set(fields_of(screen, "source"))
    form = {k: html.unescape(v) for k, v in re.findall(
        r"<input type=['\"]hidden['\"] name=['\"]([^'\"]+)['\"] value=['\"]([^'\"]*)['\"]", screen)
        if k not in ("csrf", "decision")}
    st, _, again = wsgi(app, "", "/install/decide", "POST", form, pairs=[("decision", "accept")])
    assert st == "409 Conflict" and "plugin:heads-up" in again and "install/decide" in again
    assert set(fields_of(again, "source")) == {src} and Path(src).exists()
    assert pm.state(D) == "available"
    st, _, _ = wsgi(app, "", "/install/decide", "POST", form,
                    pairs=[("decision", "accept"), ("ack", "plugin:heads-up")])
    assert st == "303 See Other" and pm.state(D) == "installed" and not Path(src).exists()


def test_missing_line_names_no_exception_when_the_hosts_callable_raises(tmp_path):
    """REQ-PLIST-PAGE-MISSING: the one `bad-sources` line names no exception
    class and carries none of its text; control: the same callable, fixed, shows the list."""
    calls = {"fail": True}

    def sources():
        if calls["fail"]:
            raise ValueError("secret-detail-of-the-host")
        return (source(),)
    host, pm, app, net = _app(tmp_path, sources, {source().address: list_bytes()})
    page = wsgi(app, "", "/")[2]
    (line,) = re.findall(r'<p class="pm-list-missing">(.*?)</p>', page)
    assert "bad-sources" in line and "ValueError" not in page and "secret-detail" not in page, line
    assert "Traceback" not in page
    calls["fail"] = False
    page = wsgi(app, "", "/")[2]
    assert 'class="pm-list-missing"' not in page and 'class="pm-source-name">maker<' in page


def test_staged_wheel_is_deleted_when_a_gated_refuse_is_refused(tmp_path):
    """REQ-PLIST-STAGING: a refuse refused because the package changed since the
    screen was shown deletes the staged wheel too (control: the fetch alone keeps it)."""
    data, item = _served(tmp_path)
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "", "/")
    st, _, screen = _post_fetch(app, source="maker", domain=D)
    (src,) = set(fields_of(screen, "source"))
    assert Path(src).exists()                                   # control: staged after the fetch
    st, _, _ = wsgi(app, "", "/install/decide", "POST",
                    {"source": src, "sha256": "0" * 64, "decision": "refuse"})
    assert st == "409 Conflict" and not Path(src).exists() and pm.state(D) == "available"


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    return make_ca(tmp_path_factory.mktemp("plist-pages-ca"))


def test_a_slow_source_holds_no_page_past_the_deadline(tmp_path, ca, monkeypatch):
    """REQ-PLIST-PAGE-FLOW / REQ-PLIST-PAGE-MISSING: with a source that drips its
    headers, two index requests at once both answer within LIST_TIMEOUT_S plus a margin, and
    the lock still makes one read (the second gets the cached failure)."""
    monkeypatch.setattr(plugin_list, "LIST_TIMEOUT_S", 1.0)

    def drip(srv, s, path):
        for ch in b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 40:
            if srv.stop.wait(0.25):
                return
            s.sendall(bytes([ch]))
    srv = RawTLS(ca[1], ca[2], drip)
    slow = ListSource("slow", srv.url("/p.json"))
    host, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    app = make_app(pm, list_sources=(slow,), list_transport=transport_for(ca[0]))
    took, pages = [], []

    def one():
        t0 = time.monotonic()
        pages.append(wsgi(app, "", "/")[2])
        took.append(time.monotonic() - t0)
    try:
        threads = [threading.Thread(target=one) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    finally:
        srv.close()
    assert len(took) == 2 and max(took) < 2.5, [round(t, 2) for t in took]
    assert srv.accepts == 1
    assert all('could not be read: timeout' in p for p in pages)


# --------------------------------------------------------------------------- #
# REQ-PLIST-ENTRY-CHECK, REQ-PLIST-PAGE-MISSING: one bad entry never stops the
# others or the page
# --------------------------------------------------------------------------- #
_HOSTILE = {
    "a lone surrogate in name": ({"name": "Bad\ud800tool"}, "name"),
    "a lone surrogate in description": ({"description": "Bad \udfff text"}, "description"),
    "a lone surrogate in a requirement": ({"requirements": ["ok", "x\ud800"]}, "requirements"),
    "5000 digits in requires_python": ({"requires_python": ">=3." + "1" * 5000}, "requires_python"),
    "5000 digits in contract": ({"contract": "0." + "1" * 5000}, "contract"),
}


def _hostile_list(tmp_path, over):
    """(the good entry's wheel and object, the list bytes): the good hello_world entry
    first, then ``bad_tool`` with ``over`` applied."""
    data, good = _served(tmp_path)
    bad = entry("b" * 64, domain="bad_tool", **over)
    return data, good, list_bytes(good, bad)


@pytest.mark.parametrize("case", list(_HOSTILE))
def test_a_hostile_entry_leaves_the_index_page_and_the_other_entries(tmp_path, case):
    """The bad entry is invalid with a reason naming its field; the good entry beside it and
    the installed plug-in are on the page, which answers 200 (control: the good entry alone
    renders the same article)."""
    over, field = _HOSTILE[case]
    data, good, raw = _hostile_list(tmp_path, over)
    host, pm, app, net = _app(tmp_path, (source(),), {source().address: raw})
    install(pm, fixture_copy(tmp_path, "v1", name="installed"))
    st, _, page = wsgi(app, "", "/")
    assert st == "200 OK" and f"/plugin/{D}'>{D}</a>" in page
    one, two = articles(page)
    assert "pm-entry-installed" in one and "installed 1.0.0" in one
    assert '<h3 class="pm-name">bad_tool</h3>' in two and "pm-entry-invalid" in two
    assert re.findall(r'pm-reason-([a-z-]+)">', two) == ["bad-field"]
    (why,) = re.findall(r'class="pm-reason pm-reason-bad-field">bad-field: ([^<]*)<', two)
    assert html.unescape(why).startswith(f"{field}: "), why
    page.encode("utf-8")
    # control: the same list without the bad entry renders the same good article
    net.routes[source().address] = list_bytes(good)
    wsgi(app, "", "/list/reload", "POST")
    assert articles(wsgi(app, "", "/")[2]) == [one]


@pytest.mark.parametrize("case", list(_HOSTILE))
def test_a_hostile_entry_leaves_available_and_the_other_entries(tmp_path, case):
    """``available`` returns the bad entry as invalid, naming its field, and the good entry
    beside it as runnable; a second source is untouched (control: the good entry alone)."""
    over, field = _HOSTILE[case]
    data, good, raw = _hostile_list(tmp_path, over)
    other = source("other")
    host, pm, app, net = _app(tmp_path, (source(), other),
                              {source().address: raw, other.address: list_bytes(good)})
    first, second = pm.available((source(), other), transport=net)
    assert first.error is None and second.error is None
    assert [(av.label, av.status) for av in first.entries] == [(D, "runnable"), ("bad_tool", "invalid")]
    (why,) = first.entries[1].reasons
    assert why.code == "bad-field" and why.text.startswith(f"{field}: "), why
    why.text.encode("utf-8")
    assert [(av.label, av.status) for av in second.entries] == [(D, "runnable")]


def test_a_contract_or_python_number_of_nine_digits_is_read_and_ten_is_invalid(tmp_path):
    """The bound is 9 digits a number: at 9 the entry is checked as usual (blocked for a
    contract or Python this host does not have), at 10 it is invalid."""
    _, pm = make(tmp_path)
    for field, nine, ten in (("contract", "0." + "9" * 9, "0." + "1" * 10),
                             ("requires_python", ">=3." + "9" * 9, ">=3." + "1" * 10)):
        items = (entry("1" * 64, **{field: nine}), entry("2" * 64, domain="ten_digits", **{field: ten}))
        a, b = pm.mark(plugin_list.ParsedList(source(), items))
        assert a.status == "blocked", (field, a.reasons)
        assert b.status == "invalid" and [r.code for r in b.reasons] == ["bad-field"], field
        assert b.reasons[0].text.startswith(f"{field}: ")


# --------------------------------------------------------------------------- #
# REQ-PLIST-STAGING, REQ-PLIST-CONFIGURE: the list routes
# --------------------------------------------------------------------------- #
def test_staged_wheel_is_deleted_when_list_fetch_is_refused_at_prepare(tmp_path):
    """A refusal of prepare_install or prepare_upgrade after list/fetch has staged the
    wheel answers 409 and deletes the staged wheel (control: the host's policy accepts,
    the screen is shown and the wheel is kept)."""
    from compose_plugins.host import HostPolicy

    def contract_03(d):
        d["contract"] = "0.3"
    data = hello_wheel(tmp_path, "v03", edit=contract_03)
    item = entry(sha(data), contract="0.3")
    host, pm, app, net = _app(tmp_path, (source(),),
                              {source().address: list_bytes(item), item["artifact_url"]: data})
    wsgi(app, "", "/")
    staged = plugin_list.downloads_dir(host.state_root) / f"{item['sha256']}.whl"
    host.policy = lambda view: HostPolicy(refuse="not on this host")
    st, _, page = _post_fetch(app, source="maker", domain=D)
    assert st == "409 Conflict" and "not on this host" in page
    assert net.count(item["artifact_url"]) == 1 and not staged.exists() and _staged(host) == []
    host.policy = lambda view: HostPolicy()              # control: accepted, the wheel kept
    st, _, page = _post_fetch(app, source="maker", domain=D)
    assert st == "200 OK" and staged.exists()
    staged.unlink()
    # the upgrade: 1.0.0 installed, the list offers 2.0.0, and the upgrade is refused
    install(pm, fixture_copy(tmp_path, "v1"))

    def v2_03(d):
        d["contract"] = "0.3"
    v2 = hello_wheel(tmp_path, "v2-03", version="v2", edit=v2_03)
    up = entry(sha(v2), version="2.0.0", contract="0.3",
               artifact_url=artifact(file="hello_world-2.0.0-py3-none-any.whl"))
    net.routes.update({source().address: list_bytes(up), up["artifact_url"]: v2})
    wsgi(app, "", "/list/reload", "POST")
    assert "review upgrade" in articles(wsgi(app, "", "/")[2])[0]
    host.policy = lambda view: HostPolicy(refuse="no upgrade today")
    st, _, page = _post_fetch(app, source="maker", domain=D)
    assert st == "409 Conflict" and "no upgrade today" in page
    assert net.count(up["artifact_url"]) == 1 and _staged(host) == []
    host.policy = lambda view: HostPolicy()              # control
    st, _, page = _post_fetch(app, source="maker", domain=D)
    assert st == "200 OK" and _staged(host) == [f"{up['sha256']}.whl"]
    assert pm.record(D)["version"] == "1.0.0"


def test_list_reload_calls_the_list_sources_callable(tmp_path):
    """REQ-PLIST-CONFIGURE: the callable is called on list/reload as on the index and on
    list/fetch; reload still answers 303 when the callable fails (control: a tuple of
    sources is read as before)."""
    calls = {"n": 0, "fail": False}

    def sources():
        calls["n"] += 1
        if calls["fail"]:
            raise RuntimeError("the settings could not be read")
        return (source(),)
    host, pm, app, net = _app(tmp_path, sources, {source().address: list_bytes()})
    wsgi(app, "", "/")
    assert calls["n"] == 1
    st, hd, _ = wsgi(app, "", "/list/reload", "POST")
    assert st == "303 See Other" and calls["n"] == 2
    calls["fail"] = True
    st, hd, _ = wsgi(app, "", "/list/reload", "POST")
    assert st == "303 See Other" and hd["Location"] == "/" and calls["n"] == 3
    calls["fail"] = False
    wsgi(app, "", "/")
    assert calls["n"] == 4 and net.count(source().address) == 2
