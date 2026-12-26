"""The pages of a Plugin Manager whose host passes no list source, normalized, for the
byte-for-byte check of spec 102 (``test_plist_pages.py``). This module uses only what
compose-plugins 0.6.0 already had, so the same function made the stored copy
(``data/plist_golden/pages-no-sources.json``) from origin/main 0bb2466, before the list."""
from __future__ import annotations

import re

from v02_helpers import wsgi
from wave2_helpers import fixture_copy, install, make

#: (name, mount prefix, method, path, form)
PAGES = (
    ("index-empty", "", "GET", "/", None),
    ("index", "", "GET", "/", None),
    ("index-mounted", "/plugin-manager", "GET", "/", None),
    ("detail", "", "GET", "/plugin/hello_world", None),
    ("consent-records", "", "GET", "/consent", None),
    ("upgrade-consent-screen", "/plugin-manager", "POST", "/plugin/hello_world/upgrade/prepare", "v2"),
    ("install-refused-409", "", "POST", "/install/prepare", "v1"),
    ("not-found-404", "/plugin-manager", "GET", "/nope", None),
    ("list-route-404", "", "POST", "/list/fetch", "v1"),
    ("csrf-403", "", "POST", "/install/prepare", "no-csrf"),
)


def _normal(text: str, app, tmp) -> str:
    text = text.replace(app.csrf_token("op"), "{CSRF}").replace(str(tmp), "{TMP}")
    return re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)?", "{TIME}", text)


def render(tmp_path, make_app) -> "dict[str, list]":
    """{name: [status, sorted headers, body]} for every page of PAGES, normalized."""
    host, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    app = make_app(pm)
    v1, v2 = fixture_copy(tmp_path, "v1"), fixture_copy(tmp_path, "v2")
    out = {}
    for name, prefix, method, path, form in PAGES:
        if name == "index":
            install(pm, v1)
        fields = {"source": str(v1 if form == "v1" else v2)} if form else None
        if form == "no-csrf":
            fields["csrf"] = "wrong"
        st, hd, body = wsgi(app, prefix, path, method, fields)
        headers = sorted((k, _normal(v, app, tmp_path)) for k, v in hd.items() if k != "Content-Length")
        out[name] = [st, headers, _normal(body, app, tmp_path)]
    return out
