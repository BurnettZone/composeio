"""What a page reason may quote, and whose text a source's name is on the page (spec 102).

A reason about an entry never quotes the entry's repository; a source's name is read as
its value, whatever the host's object makes of itself.
"""
import json

from compose_plugins import plugin_list
from compose_plugins.plugin_list import ListSource
from compose_plugins.web import make_app
from plist_helpers import FakeNet, entry, list_bytes, source
from v02_helpers import wsgi
from wave2_helpers import make

ADDRESS = "https://lists.invalid/p.json"


def _index(tmp_path, src, body):
    _, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    app = make_app(pm, list_sources=(src,), list_transport=FakeNet({src.address: body}))
    status, _, page = wsgi(app, "", "/")
    assert status.startswith("200"), status
    return pm, page


def test_a_reason_quotes_no_repository(tmp_path):
    body = json.dumps({"list_version": 1,
                       "plugins": [entry("0" * 64, repository="QZXtok/name")]}).encode()
    pm, page = _index(tmp_path, source(), body)
    (res,) = pm.available((source(),), transport=FakeNet({source().address: body}))
    texts = [r.text for av in res.entries for r in av.reasons]
    assert texts and all("QZX" not in t for t in texts), texts
    assert any(t.startswith("artifact_url: ") and "repository" in t for t in texts), texts
    assert "QZX" not in page


class Renamed(str):
    """A source name equal to 'maker' whose own replace() makes another text."""

    def replace(self, *a, **k):
        return "QZXname https://u:QZXpass@h.invalid/"


def test_the_source_name_on_the_index_page_is_its_value(tmp_path):
    _, page = _index(tmp_path, ListSource(Renamed("maker"), ADDRESS), list_bytes(entry("0" * 64)))
    assert "QZX" not in page, page[page.find("QZX") - 80:page.find("QZX") + 40]
    assert '<h3 class="pm-source-name">maker</h3>' in page
    assert '<p class="pm-source-label">maker</p>' in page
    assert 'name="source" value="maker"' in page


def test_checked_sources_hold_plain_strings():
    (got,) = plugin_list.check_sources((ListSource(Renamed("maker"), Renamed(ADDRESS)),))
    assert type(got.name) is str and type(got.address) is str
    assert (got.name, got.address) == ("maker", ADDRESS)


def test_control_a_plain_source_name_is_shown(tmp_path):
    _, page = _index(tmp_path, ListSource("maker", ADDRESS), list_bytes(entry("0" * 64)))
    assert page.count(">maker<") >= 2 and 'name="source" value="maker"' in page
