"""The key ``tab`` in the manifest, its consent line, and what the host reads of it
(PPAGE-R-TAB)."""
from __future__ import annotations

import json

import pytest

from compose_plugins.errors import ManifestRefused, PluginContractRefusal
from compose_plugins.manifest import schema_for

from ppage_helpers import (  # noqa: F401 - desk is a fixture
    DOMAIN, HOME_UI, LEVELS, UI, check, content, desk, line_of, manifest,
)

SPEC = {"publishes": ["spec"]}
BOTH = {"after": "decisions", "badge": "spec"}


def with_tab(tab, notices=SPEC, **kw) -> dict:
    return manifest(**{"ui": UI, "tab": tab, "notices": notices, **kw})


def refused_fields(data: dict) -> "set[str]":
    with pytest.raises(ManifestRefused) as ei:
        check(data)
    return set(ei.value.fields)


# --------------------------------------------------------------------------- #
# The key
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tab", [
    {}, {"after": "decisions"}, {"badge": "spec"}, BOTH, {"after": "a"},
    {"after": "a" * 32}, {"after": "a_b-1"}], ids=json.dumps)
def test_tab_that_passes(tab):
    assert check(with_tab(tab)).data["tab"] == tab


def test_tab_without_ui():
    data = with_tab({"after": "decisions"})
    del data["ui"]
    assert refused_fields(data) == {"tab"}


@pytest.mark.parametrize("tab, notices", [
    ({"badge": "mail"}, SPEC), ({"after": "decisions", "badge": "mail"}, SPEC),
    ({"badge": "spec"}, {}), ({"badge": "spec"}, {"publishes": []}),
    ({"badge": "spec"}, {"subscribes": ["notice/operator/spec"]}),
    ({"badge": "spec"}, {"publishes": ["spec2", "aspec"]})], ids=json.dumps)
def test_tab_with_a_kind_that_is_not_published(tab, notices):
    assert refused_fields(with_tab(tab, notices)) == {"tab.badge"}


def test_tab_with_a_kind_but_no_notices_at_all():
    data = with_tab(BOTH)
    del data["notices"]
    assert refused_fields(data) == {"tab.badge"}


@pytest.mark.parametrize("key", ["position", "After", "label", ""])
def test_tab_with_an_unknown_field(key):
    assert refused_fields(with_tab({**BOTH, key: "decisions"})) == {f"tab.{key}"}


WRONG_WORDS = ["Decisions", "deCisions", "", "1st", "-a", "_a", "a" * 33, "two words", "a/b",
               "decisions\n", "état", "a١", None, 5, True, ["spec"], {"spec": 1}]


@pytest.mark.parametrize("word", WRONG_WORDS, ids=ascii)
@pytest.mark.parametrize("key", ["after", "badge"])
def test_tab_with_a_wrong_word(key, word):
    """A capital letter, and what else isn't a word. The other field isn't named."""
    assert refused_fields(with_tab({**BOTH, key: word})) == {f"tab.{key}"}


@pytest.mark.parametrize("tab", [None, True, "decisions", [], ["decisions"], 0], ids=repr)
def test_tab_that_is_no_object(tab):
    assert refused_fields(with_tab(tab)) == {"tab"}


def test_tab_in_the_schema_file():
    jsonschema = pytest.importorskip("jsonschema")
    reader = jsonschema.Draft202012Validator(schema_for({"contract": "0.6"}))
    for good in ({}, BOTH):
        assert list(reader.iter_errors(with_tab(good))) == []
    for bad in ({"after": "Decisions"}, {"badge": "Spec"}, {"position": "decisions"}, None):
        assert list(reader.iter_errors(with_tab(bad))), bad


# --------------------------------------------------------------------------- #
# The consent
# --------------------------------------------------------------------------- #
LINES = {
    "both": (BOTH, ['shows a tab below "decisions", with a number']),
    "after": ({"after": "decisions"}, ['shows a tab below "decisions"']),
    # the spec leaves open whether the comma goes with the words before it
    "badge": ({"badge": "spec"}, ["shows a tab, with a number", "shows a tab with a number"]),
    "none": ({}, ["shows a tab"])}


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("case", LINES)
def test_tab_consent_line(case, level):
    tab, words = LINES[case]
    assert line_of(content(with_tab(tab), level), "ui.tab") in words


def test_tab_an_update_that_adds_it_is_asked(desk):  # noqa: F811
    d = desk()
    d.install(d.source(ui=UI))
    prompt = d.update(d.source(version="1.1.0", ui=UI, tab={}))
    assert prompt.gate and len(d.host.gate_calls) == 2, "it passed without the gate"
    assert [x.grant for x in d.host.gate_calls[1].content.lines if x.added] == ["ui.tab"]
    assert "ui.tab" in d.pm.record(DOMAIN)["granted"]


# --------------------------------------------------------------------------- #
# What the host reads
# --------------------------------------------------------------------------- #
READ = [(BOTH, BOTH), ({"after": "decisions"}, {"after": "decisions", "badge": None}),
        ({"badge": "spec"}, {"after": None, "badge": "spec"}),
        ({}, {"after": None, "badge": None})]


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("tab, want", READ, ids=json.dumps)
def test_tab_for_the_host(desk, tab, want, level):  # noqa: F811
    """The same in each state of the plug-in, and after a restart of the host."""
    d = desk(level=level)
    d.install(d.source(ui=UI, notices=SPEC, tab=tab))
    seen = [d.pm.tab(DOMAIN)]
    d.enable()
    seen.append(d.pm.tab(DOMAIN))
    d.again()
    seen.append(d.pm.tab(DOMAIN))
    d.disable()
    seen.append(d.pm.tab(DOMAIN))
    assert seen == [want] * 4


@pytest.mark.parametrize("keys", [{}, {"ui": UI}, {"ui": UI, "notices": SPEC},
                                  {"ui": UI, "contract": "0.5"}], ids=json.dumps)
def test_tab_for_the_host_of_a_plugin_without_one(desk, keys):  # noqa: F811
    d = desk()
    d.install(d.source(**keys))
    assert d.pm.tab(DOMAIN) is None


def test_tab_for_the_host_of_an_unknown_domain(desk):  # noqa: F811
    d = desk()
    d.install(d.source(ui=UI, tab={}))
    with pytest.raises(PluginContractRefusal):
        d.pm.tab("nobody_knows_it")
    d.pm.uninstall(DOMAIN, operator="op")
    with pytest.raises(PluginContractRefusal):
        d.pm.tab(DOMAIN)


@pytest.mark.parametrize("old, new", [
    ({"tab": {"after": "decisions"}}, {"tab": {"after": "watches", "badge": "spec"}}),
    ({"tab": BOTH}, {"tab": {}}), ({"tab": BOTH}, {}), ({}, {"tab": BOTH})], ids=json.dumps)
@pytest.mark.parametrize("more", [{}, {"ui": HOME_UI}], ids=["tab-only", "asks-for-more"])
def test_tab_for_the_host_after_an_update(desk, old, new, more):  # noqa: F811
    """First the operator refuses the update, then agrees to it."""
    def read(keys):
        return {"after": None, "badge": None, **keys["tab"]} if "tab" in keys else None
    d = desk()
    d.install(d.source(ui=UI, notices=SPEC, **old))
    d.enable()
    src = d.source(**{"version": "1.1.0", "ui": UI, "notices": SPEC, **new, **more})
    with pytest.raises(PluginContractRefusal):
        d.update(src, accepted=False)
    assert d.pm.tab(DOMAIN) == read(old), "a refused update changed it"
    d.update(src)
    assert d.pm.tab(DOMAIN) == read(new)
