"""Contract 0.3: the web manager mounts under any ``SCRIPT_NAME`` unchanged, and a
host keeps agents off every state-changing route
([CXC-PC-V03-MOUNTABLE-WEB-MANAGER], [CXC-PC-V03-T-MOUNT],
[CXC-PC-V03-HOST-AGENT-BLOCK], [CXC-PC-V03-T-HOST-AGENT-BLOCK]).
"""
from __future__ import annotations

import io
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

import pytest

from v03_helpers import AGENT, D, Host03, acks_of, consent_lines, do_install, log_lines, make03, \
    pkg, tree_state

W = {"id": "heads-up", "title": "Heads up", "text": "Take care with this one."}


class Urls(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.urls, self.hidden, self.boxes = [], {}, []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for k in ("href", "src", "action"):
            if k in a:
                self.urls.append(a[k])
        if tag == "input" and a.get("type") == "hidden":
            self.hidden.setdefault(a["name"], a.get("value", ""))
        if tag == "input" and a.get("type") == "checkbox":
            self.boxes.append(a["value"])


def call(app, script_name, path, method="GET", form=None, ident="op", pairs=()):
    form = dict(form or {})
    if method == "POST" and "csrf" not in form:
        inner = getattr(app, "inner", app)
        form["csrf"] = inner.csrf_token(ident)
    body = urlencode(list(form.items()) + list(pairs)).encode()
    environ = {"REQUEST_METHOD": method, "SCRIPT_NAME": script_name, "PATH_INFO": path,
               "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body),
               "REMOTE_ADDR": "127.0.0.1", "_ident": ident, "wsgi.url_scheme": "http",
               "HTTP_HOST": "127.0.0.1:8080"}
    out = {}

    def sr(status, headers):
        out["status"], out["headers"] = status, dict(headers)
    data = b"".join(app(environ, sr)).decode()
    return out["status"], out["headers"], data


# =========================================================================== #
# [CXC-PC-V03-T-MOUNT]
# =========================================================================== #
def _crawl(tmp_path, tag, script_name, shown_prefix, pk):
    """Drive every screen under ``script_name``; returns (pages by step, every url seen)."""
    from compose_plugins.host import Panel
    from compose_plugins.web import PluginManagerApp
    host, pm = make03(tmp_path / f"state-{tag}", auth=lambda env: env.get("_ident"),
                      panels=[Panel("hello", "Hello panel", lambda env, ident: "<p>hello</p>")])
    app = PluginManagerApp(pm)
    pages, urls = {}, []

    def go(step, path, method="GET", form=None, pairs=(), expect=None):
        st, hd, page = call(app, script_name, path, method, form, pairs=pairs)
        if expect is not None:
            assert st.startswith(expect), (step, st, page)
        pages[step] = (st, page)
        urls.extend(Urls(page).urls)
        if "Location" in hd:
            urls.append(hd["Location"])
            pages[step + ":location"] = (st, hd["Location"])
        return st, hd, page

    go("index", "/", expect="200")
    go("index-empty-path-info", "", expect="200")
    go("consent-screen-with-warning", "/install/prepare", "POST", {"source": str(pk["warn"])},
       expect="200")
    form = {k: v for k, v in Urls(pages["consent-screen-with-warning"][1]).hidden.items()
            if k != "decision"}
    go("install-decide", "/install/decide", "POST", form,
       pairs=[("decision", "accept"), ("ack", "plugin:heads-up")], expect="303")
    go("detail", f"/plugin/{D}", expect="200")
    go("enable", f"/plugin/{D}/enable", "POST", expect="303")
    go("upgrade-no-gate", f"/plugin/{D}/upgrade/prepare", "POST", {"source": str(pk["bump"])},
       expect="200")
    nogate = Urls(pages["upgrade-no-gate"][1]).hidden
    go("upgrade-cancel", f"/plugin/{D}/upgrade/decide", "POST", nogate,
       pairs=[("decision", "cancel")], expect="303")
    go("upgrade-gated", f"/plugin/{D}/upgrade/prepare", "POST", {"source": str(pk["v2"])},
       expect="200")
    go("uninstall-confirm", f"/plugin/{D}/uninstall/prepare", "POST", expect="200")
    go("uninstall-cancel", f"/plugin/{D}/uninstall/decide", "POST",
       Urls(pages["uninstall-confirm"][1]).hidden, pairs=[("decision", "cancel")], expect="303")
    go("consent-records", "/consent", expect="200")
    go("panel", "/panel/hello", expect="200")
    go("not-found", "/nope", expect="404")
    go("refusal-409", f"/plugin/{D}/upgrade/prepare", "POST", {"source": "/no/such/dir"},
       expect="409")
    go("csrf-403", f"/plugin/{D}/disable", "POST", {"csrf": "wrong"}, expect="403")
    go("configure", f"/plugin/{D}/configure", "POST", {"config": '{"greeting": "x"}'},
       expect="303")
    go("disable", f"/plugin/{D}/disable", "POST", expect="303")
    host.auth_hook = lambda env: None
    go("denied", "/", expect="403")
    host.auth_hook = lambda env: env.get("_ident")
    # normalise: the prefix, the per-app csrf tokens
    norm = {}
    for step, (st, page) in pages.items():
        page = page.replace(shown_prefix, "{P}") if shown_prefix else page
        page = re.sub(r"(name='csrf' value=')[0-9a-f]{64}", r"\1{CSRF}", page)
        page = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z", "{TIME}", page)
        norm[step] = (st, page)
    pm.close()                 # release the in-process module so the next crawl runs alike
    return norm, urls


@pytest.fixture
def packages(tmp_path):
    return {"warn": pkg(tmp_path, "m-warn", warnings=[W]),
            "bump": pkg(tmp_path, "m-bump", warnings=[W], version_str="1.0.1"),
            "v2": pkg(tmp_path, "m-v2", version="v2")}


def test_CXC_PC_V03_T_MOUNT(tmp_path, packages):
    prefixes = ["", "/plugin-manager", "/gnomon/config/plugins"]
    results = {}
    for i, pre in enumerate(prefixes):
        norm, urls = _crawl(tmp_path, f"p{i}", pre, pre, packages)
        results[pre] = norm
        assert urls, "the crawl saw no link"
        for u in urls:
            if pre:
                assert u == pre or u.startswith(pre + "/"), (pre, u)
            else:
                assert u.startswith("/"), u
            assert not u.startswith("//"), u
            assert (u + "/").startswith(pre + "/") if pre else True
    # the same pages apart from the prefix itself
    base = results[""]
    for pre in prefixes[1:]:
        assert set(results[pre]) == set(base)
        for step in base:
            assert results[pre][step][0] == base[step][0], (pre, step)
            # the same page once the prefix itself is taken out
            assert results[pre][step][1].replace("{P}", "") == base[step][1], (pre, step)


def test_CXC_PC_V03_T_MOUNT_trailing_slash_behaves_as_without(tmp_path, packages):
    a, ua = _crawl(tmp_path, "ts-a", "/plugin-manager", "/plugin-manager", packages)
    b, ub = _crawl(tmp_path, "ts-b", "/plugin-manager/", "/plugin-manager", packages)
    assert a == b
    assert ua == ub and all(u.startswith("/plugin-manager") and not u.startswith(
        "/plugin-manager//") for u in ub)


def test_CXC_PC_V03_T_MOUNT_every_0_3_screen_is_covered_by_the_crawl(tmp_path, packages):
    norm, urls = _crawl(tmp_path, "cov", "/plugin-manager", "/plugin-manager", packages)
    assert "name='ack'" in norm["consent-screen-with-warning"][1]           # warning controls
    assert ">Upgrade<" in norm["upgrade-no-gate"][1]                       # the no-gate screen
    assert ">Accept<" in norm["upgrade-gated"][1]                          # the gated screen
    assert "name='data'" in norm["uninstall-confirm"][1]                   # the data choice
    assert "{P}/panel/hello" in norm["index"][1]                           # extra_panels
    assert norm["index"] == norm["index-empty-path-info"]                  # PATH_INFO empty


# =========================================================================== #
# [CXC-PC-V03-T-HOST-AGENT-BLOCK]: a stub host with a router that blocks agents
# =========================================================================== #
STATE_CHANGING = [
    ("POST", "/install/prepare"), ("POST", "/install/decide"),
    ("POST", f"/plugin/{D}/enable"), ("POST", f"/plugin/{D}/disable"),
    ("POST", f"/plugin/{D}/configure"),
    ("POST", f"/plugin/{D}/upgrade/prepare"), ("POST", f"/plugin/{D}/upgrade/decide"),
    ("POST", f"/plugin/{D}/uninstall"), ("POST", f"/plugin/{D}/uninstall/prepare"),
    ("POST", f"/plugin/{D}/uninstall/decide"),
    # (spec 102) the list routes: a fetch stages a download and shows the consent screen
    ("POST", "/list/fetch"), ("POST", "/list/reload"),
]
READ_ONLY = [("GET", "/"), ("GET", f"/plugin/{D}"), ("GET", "/consent")]
BLOCKED = re.compile(r"^/(install/|list/|plugin/[^/]+/(enable|disable|configure|upgrade/|uninstall))")


class StubHostRouter:
    """The host's own router: the library never tells a person from an agent, so the
    HOST blocks identities it classes as agents from every state-changing route
    under its mount, by path prefix, before the request reaches the library."""

    def __init__(self, app, mount, spy):
        self.app, self.mount, self.spy = app, mount, spy
        self.inner = app

    def is_agent(self, environ) -> bool:
        return str(environ.get("_ident", "")).startswith("agent:")

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if self.is_agent(environ) and BLOCKED.match(path):
            start_response("403 Forbidden", [("Content-Type", "text/plain")])
            return [b"agents may not use this route"]
        self.spy.append((environ["REQUEST_METHOD"], path, environ["_ident"]))
        return self.app(environ, start_response)


def test_CXC_PC_V03_T_HOST_AGENT_BLOCK(tmp_path):
    from compose_plugins.web import PluginManagerApp
    host, pm = make03(tmp_path, auth=lambda env: env.get("_ident"))
    do_install(pm, pkg(tmp_path, "ab"), operator="op")
    spy = []
    router = StubHostRouter(PluginManagerApp(pm), "/mount", spy)
    before = (tree_state(pm), len(host.gate_calls), len(log_lines(pm)), len(consent_lines(pm)))
    for method, path in STATE_CHANGING:
        st, hd, body = call(router, "/mount", path, method, {"source": "/x"}, ident="agent:claude")
        assert not st.startswith("2") and st.startswith("403"), (path, st)
    assert spy == []                                        # nothing reached the library
    assert (tree_state(pm), len(host.gate_calls), len(log_lines(pm)),
            len(consent_lines(pm))) == before               # the gate, the log, installs.json
    for method, path in READ_ONLY:
        st, hd, body = call(router, "/mount", path, method, ident="agent:claude")
        assert st == "200 OK", (path, st)
    assert [s[:2] for s in spy] == [m_p for m_p in READ_ONLY]
    spy.clear()
    for method, path in STATE_CHANGING:                     # as an operator they reach it
        st, hd, body = call(router, "/mount", path, method, {"source": "/x"}, ident="op")
        assert st != "403 Forbidden" or "CSRF" in body
    assert [s[:2] for s in spy] == STATE_CHANGING


def test_CXC_PC_V03_T_HOST_AGENT_BLOCK_the_block_list_covers_the_library_route_table():
    """Drift check: every state-changing route of the library is in the list the
    stub router blocks, and a read-only GET is the only other thing it serves."""
    import inspect
    from compose_plugins import web
    app = web.PluginManagerApp
    # (spec 102) the route table is _route and its three steps: the GETs, plugin/<domain>/<op>
    # and the list routes; every route that is not a GET is a POST (_admit refuses the rest)
    src, plugin_src, list_src, get_src = (inspect.getsource(f) for f in (
        app._route, app._plugin_post, app._list_post, app._get))
    assert 'if method == "GET":' in src and "return self._get(" in src
    ops = set(re.findall(r'op == "([a-z/]+)"', plugin_src)) | {
        x for t in re.findall(r'op in \("([a-z/]+)", "([a-z/]+)"\)', plugin_src) for x in t}
    posts = set(re.findall(r'parts == \["([a-z]+)", "([a-z]+)"\]:', src))
    posts |= {("list", op) for op in re.findall(r'op [!=]= "([a-z]+)"', list_src)}
    assert posts == {("install", "prepare"), ("install", "decide"), ("list", "reload"),
                     ("list", "fetch")}, posts
    assert ops == {"enable", "disable", "uninstall", "uninstall/prepare", "uninstall/decide",
                   "configure", "upgrade/prepare", "upgrade/decide"}, ops
    covered = {p for _, p in STATE_CHANGING}
    for a, b in posts:
        assert f"/{a}/{b}" in covered
    for op in ops:
        assert f"/plugin/{D}/{op}" in covered, op
    reads = re.findall(r"return self\._", get_src)
    assert len(reads) >= 3                                   # index, consent, panel, detail
    assert all(BLOCKED.match(p) for _, p in STATE_CHANGING)
    assert not any(BLOCKED.match(p) for _, p in READ_ONLY)
    assert not BLOCKED.match("/panel/hello")                 # a read-only page stays reachable
