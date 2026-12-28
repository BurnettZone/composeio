"""Contract 0.3: the version table, ``capabilities``, ``warnings``, the grant-free
config advisory ([CXC-PC-V03-VERSION-0-3], [CXC-PC-V03-CAPABILITIES],
[CXC-PC-V03-WARNINGS], [CXC-PC-V03-GRANT-FREE-CONFIG] and their tests).
"""
from __future__ import annotations

import copy
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from v03_helpers import AGENT, D, do_install, make03, pkg

PKG_ROOT = Path(__file__).resolve().parents[1]
#: sha256 of the schema files as shipped with compose-plugins 0.2.0 (the 0.1 file
#: is also 0.1.0's); measured from the released wheel on 2026-11-28
SCHEMA_SHA = {
    "0.1": "39a3bd09eab9f0d6dad2854ea5798bb60533dd8a98ef8243dd4a271cd6abd31a",
    "0.2": "fad673171249745025a0fd4ea504509d49a6516c9ca7b2c999fe021cabecd5a9",
}


def _schema_bytes(name):
    from importlib import resources
    return resources.files("compose_plugins.schema").joinpath(name).read_bytes()


# =========================================================================== #
# [CXC-PC-V03-T-VERSION-TABLE]
# =========================================================================== #
ROWS = [
    # id, contract, extra manifest keys, must install, text the refusal must hold
    ("r1-0.2-plain", "0.2", {}, True, ()),
    ("r2-0.2-capabilities", "0.2", {"capabilities": [AGENT]}, False,
     ("capabilities", "defined from contract 0.3")),
    ("r3-0.2-warnings", "0.2", {"warnings": [{"id": "w", "title": "t", "text": "x"}]}, False,
     ("warnings", "defined from contract 0.3")),
    ("r4-0.3-plain", "0.3", {}, True, ()),
    ("r5-0.3-capabilities", "0.3", {"capabilities": [AGENT]}, True, ()),
    ("r6-0.3-warnings", "0.3", {"warnings": [{"id": "w", "title": "t", "text": "x"}]}, True, ()),
    ("r7-0.3-both", "0.3", {"capabilities": [AGENT],
                            "warnings": [{"id": "w", "title": "t", "text": "x"}]}, True, ()),
    # [CXC-PC-V05-VERSION-0-5] rule (4): the refused newer MINOR is "0.8" from 0.7
    ("r8-0.8-plain", "0.8", {}, False, ("0.8", "0.7")),
    ("r9-0.1-warnings", "0.1", {"warnings": [{"id": "w", "title": "t", "text": "x"}]}, False,
     ("warnings", "defined from contract 0.3")),
]


@pytest.mark.parametrize("rid,contract,extra,ok,words", ROWS, ids=[r[0] for r in ROWS])
def test_CXC_PC_V03_T_VERSION_TABLE_rows(tmp_path, rid, contract, extra, ok, words):
    from compose_plugins.errors import ManifestRefused
    host, pm = make03(tmp_path / f"st-{rid}")
    src = pkg(tmp_path, rid, contract=contract, **copy.deepcopy(extra))
    if ok:
        do_install(pm, src)
        assert pm.state(D) == "installed"
        return
    with pytest.raises(ManifestRefused) as ei:
        pm.prepare_install(src)
    text = str(ei.value)
    print(text)
    for w in words:
        assert w in text
    assert pm.state(D) == "available"
    do_not_install = host.install_root
    assert list(do_not_install.iterdir()) == []


def _with_path_property(contract):
    def edit(d):
        d["contract"] = contract
        d["config_schema"]["properties"]["path"] = {"type": "string"}
    return edit


@pytest.mark.parametrize("contract,n_advisories", [("0.2", 0), ("0.3", 1)])
def test_CXC_PC_V03_T_VERSION_TABLE_path_property(tmp_path, contract, n_advisories):
    from wave2_helpers import fixture_copy
    host, pm = make03(tmp_path)
    src = fixture_copy(tmp_path, "v1", edit=_with_path_property(contract), name="pathpkg")
    p = pm.prepare_install(src)
    adv = p.manifest.advisories
    assert len(adv) == n_advisories
    if adv:
        assert adv[0].code == "config-grant-bearing"
        assert adv[0].field == "config_schema/properties/path"
    do_install(pm, src)                      # both install (the advisory never refuses)
    assert pm.state(D) == "installed"


def test_CXC_PC_V03_T_VERSION_TABLE_constants_and_schema_files():
    import compose_plugins.manifest as M
    from compose_plugins.version import HOST_CONTRACT
    assert HOST_CONTRACT == "0.7"      # [CXC-PC-V05-VERSION-0-5] rule (1)
    s3 = json.loads(_schema_bytes("manifest-0.3.schema.json"))
    assert s3["x-compose-plugins-contract"] == "0.3"     # the 0.3 file stays 0.3 (rule (6))
    assert s3["properties"]["contract"]["enum"] == ["0.0", "0.1", "0.2", "0.3"]
    assert _schema_bytes("manifest-0.3.schema.json").decode() == M.render_schema_file("0.3")
    import hashlib
    for c in ("0.1", "0.2"):
        got = hashlib.sha256(_schema_bytes(f"manifest-{c}.schema.json")).hexdigest()
        assert got == SCHEMA_SHA[c], (c, got)
        assert json.loads(_schema_bytes(f"manifest-{c}.schema.json"))[
            "x-compose-plugins-contract"] == c
    assert M.schema_for({"contract": "0.3"})["x-compose-plugins-contract"] == "0.3"
    # [CXC-PC-V05-VERSION-0-5] rule (6): the host's own schema is the 0.5 file
    assert M.schema()["x-compose-plugins-contract"] == HOST_CONTRACT == "0.7"


def test_CXC_PC_V03_VERSION_0_3_reads_0_1_0_2_0_3_and_refuses_0_4_naming_both():
    from compose_plugins.errors import ContractVersionRefused
    from compose_plugins.version import check_contract
    # [CXC-PC-V05-VERSION-0-5] rules (2) and (4): 0.7 is read, "0.8" is refused naming both
    for c in ("0.0", "0.1", "0.2", "0.3", "0.4", "0.5", "0.6", "0.7"):
        check_contract(c)
    with pytest.raises(ContractVersionRefused) as ei:
        check_contract("0.8")
    assert "contract 0.8" in str(ei.value) and "contract 0.7" in str(ei.value)
    assert ei.value.manifest == "0.8" and ei.value.host == "0.7"


# =========================================================================== #
# [CXC-PC-V03-T-CAPABILITIES-WARNINGS-TABLE]
# =========================================================================== #
def _w(**kw):
    return {"id": "heads-up", "title": "Heads up", "text": "Take care.", **kw}


def _bad(**drop_or_set):
    w = _w()
    for k, v in drop_or_set.items():
        if v is None:
            w.pop(k)
        else:
            w[k] = v
    return w


CAP_REFUSED = [
    ("not-a-list", "capabilities", AGENT),
    ("entry-not-a-string", "capabilities[0]", [1]),
    ("uppercase", "capabilities[0]", ["Agent-Messaging"]),
    ("underscore", "capabilities[0]", ["agent_messaging"]),
    ("empty-string", "capabilities[0]", [""]),
    ("duplicate", "capabilities[1]", [AGENT, AGENT]),
    ("too-many", "capabilities", [f"cap-{i}" for i in range(17)]),
    ("too-long", "capabilities[0]", ["a" * 65]),
]
CAP_ACCEPTED = [[], [AGENT], [AGENT, "x-example"], ["a" * 64]]

WARN_REFUSED = [
    ("not-a-list", "warnings", _w()),
    ("entry-not-an-object", "warnings[0]", ["text"]),
    ("missing-title", "warnings[0].title", [_bad(title=None)]),
    ("missing-id", "warnings[0].id", [_bad(id=None)]),
    ("missing-text", "warnings[0].text", [_bad(text=None)]),
    ("unknown-key", "warnings[0].extra", [_w(extra="x")]),
    ("id-uppercase", "warnings[0].id", [_w(id="Heads")]),
    ("id-too-long", "warnings[0].id", [_w(id="a" * 65)]),
    ("id-repeats", "warnings[1].id", [_w(), _w(title="Other")]),
    ("title-blank", "warnings[0].title", [_w(title="   ")]),
    ("title-multi-line", "warnings[0].title", [_w(title="a\nb")]),
    ("title-too-long", "warnings[0].title", [_w(title="t" * 121)]),
    ("text-blank", "warnings[0].text", [_w(text=" \n ")]),
    ("text-too-long", "warnings[0].text", [_w(text="x" * 2001)]),
    ("text-control", "warnings[0].text", [_w(text="a\x01b")]),
    ("text-carriage-return", "warnings[0].text", [_w(text="a\rb")]),
    ("too-many", "warnings", [_w(id=f"w{i}") for i in range(9)]),
]
WARN_ACCEPTED = [[], [_w()], [_w(text="line one\nline two\nline three")],
                 [_w(id=f"w{i}") for i in range(8)], [_w(title="t" * 120, text="x" * 2000)]]


@pytest.mark.parametrize("cid,field,value", CAP_REFUSED, ids=[c[0] for c in CAP_REFUSED])
def test_CXC_PC_V03_T_CAPABILITIES_WARNINGS_TABLE_capabilities_refused(tmp_path, cid, field,
                                                                         value):
    from compose_plugins.errors import ManifestRefused
    host, pm = make03(tmp_path)
    with pytest.raises(ManifestRefused) as ei:
        pm.prepare_install(pkg(tmp_path, cid, capabilities=value))
    assert field in ei.value.fields, ei.value.fields
    assert pm.state(D) == "available"


@pytest.mark.parametrize("value", CAP_ACCEPTED, ids=[json.dumps(v)[:30] for v in CAP_ACCEPTED])
def test_CXC_PC_V03_T_CAPABILITIES_WARNINGS_TABLE_capabilities_accepted(tmp_path, value):
    host, pm = make03(tmp_path)
    do_install(pm, pkg(tmp_path, "capok", capabilities=value))
    assert pm.state(D) == "installed"


@pytest.mark.parametrize("cid,field,value", WARN_REFUSED, ids=[c[0] for c in WARN_REFUSED])
def test_CXC_PC_V03_T_CAPABILITIES_WARNINGS_TABLE_warnings_refused(tmp_path, cid, field, value):
    from compose_plugins.errors import ManifestRefused
    host, pm = make03(tmp_path)
    with pytest.raises(ManifestRefused) as ei:
        pm.prepare_install(pkg(tmp_path, cid, warnings=value))
    assert field in ei.value.fields, ei.value.fields
    assert pm.state(D) == "available"


@pytest.mark.parametrize("n", range(len(WARN_ACCEPTED)))
def test_CXC_PC_V03_T_CAPABILITIES_WARNINGS_TABLE_warnings_accepted(tmp_path, n):
    from v03_helpers import acks_of
    host, pm = make03(tmp_path)
    src = pkg(tmp_path, "warnok", warnings=WARN_ACCEPTED[n])
    p = pm.prepare_install(src)
    do_install(pm, src, acknowledged_warnings=acks_of(p) or None)
    assert pm.state(D) == "installed"


def test_CXC_PC_V03_T_CAPABILITIES_WARNINGS_TABLE_render(tmp_path, monkeypatch):
    from v02_helpers import eula_package
    from compose_plugins.consent import eula_text_shown
    host, pm = make03(tmp_path)
    two = [_w(id="first", title="First warning", text="alpha\nbeta"),
           _w(id="second", title="Second warning", text="gamma <b>&</b>")]
    src = eula_package(tmp_path, contract="0.3", name="renderpkg",
                       edit=lambda d: d.update(capabilities=[AGENT, "x-example"], warnings=two))
    # the render makes no network call and imports nothing from the plug-in
    def no_net(*a, **k):
        raise AssertionError("network call during render")
    monkeypatch.setattr(socket.socket, "connect", no_net)
    monkeypatch.setattr(socket, "getaddrinfo", no_net)
    sys.modules.pop("hello_world", None)
    p = pm.prepare_install(src)
    assert "hello_world" not in sys.modules
    text = p.content.text()
    print(text)
    i_caps = text.index(f"capabilities: {AGENT}, x-example (declared by the plug-in; not verified)")
    i_eula = text.index("License agreement (EULA) declared by the plug-in")
    i_w1 = text.index("First warning")
    i_w2 = text.index("Second warning")
    assert i_caps < i_eula < i_w1 < i_w2
    assert "alpha\nbeta" in text and "gamma <b>&</b>" in text
    assert text.count("declared by the plug-in; not verified") >= 3
    # the web page: warnings after the EULA, verbatim and HTML-escaped
    from v02_helpers import web_app, wsgi
    host2, pm2, app = web_app(tmp_path / "w")
    st, hd, page = wsgi(app, "", "/install/prepare", "POST", {"source": str(src)})
    assert st == "200 OK", page
    assert page.index("EULA sha256") < page.index("First warning") < page.index("Second warning")
    assert "gamma &lt;b&gt;&amp;&lt;/b&gt;" in page and "<b>&</b>" not in page
    assert "declared by the plug-in; not verified" in page
    assert eula_text_shown(page, p)


def test_CXC_PC_V03_T_CAPABILITIES_WARNINGS_TABLE_no_declarations_render_as_0_2(tmp_path):
    """A manifest with neither field renders byte-identically to 0.2's (the
    same manifest stating 0.2 is the reference): text and page, apart from the
    footer's contract version, which is the library's own constant."""
    from v02_helpers import web_app, wsgi
    host, pm, app = web_app(tmp_path)
    pages, texts = [], []
    import re
    for c in ("0.2", "0.3"):
        src = pkg(tmp_path, f"plain{c}", contract=c)
        texts.append(pm.prepare_install(src).content.text())
        st, hd, page = wsgi(app, "", "/install/prepare", "POST", {"source": str(src)})
        assert st == "200 OK"
        page = re.sub(r"(name='(?:source|sha256|csrf)' value=')[^']*", r"\1", page)
        pages.append(re.sub(r"manifest_sha256 [0-9a-f]{64}", "manifest_sha256", page))
    assert texts[0] == texts[1]
    assert pages[0] == pages[1]
    # the footer is the library's constant, 0.5 ([CXC-PC-V05-READS-0-4-UNCHANGED] rule (3))
    assert "contract 0.7</footer>" in pages[1]


# =========================================================================== #
# [CXC-PC-V03-NC-GRANT-BEARING-CONFIG] and [CXC-PC-V03-GRANT-FREE-CONFIG]
# =========================================================================== #
def _cs(**props):
    return {"type": "object", "properties": props}


def _nc_cases():
    return {
        "target_host": (lambda d: d["config_schema"]["properties"].update(
            target_host={"type": "string"}), "config_schema/properties/target_host", "host"),
        "site-uri": (lambda d: d["config_schema"]["properties"].update(
            site={"type": "string", "format": "uri"}), "config_schema/properties/site", "uri"),
        "defs-data_path": (lambda d: d["config_schema"].update(
            {"$defs": {"endpoint": {"type": "object",
                                    "properties": {"data_path": {"type": "string"}}}}}),
                           "config_schema/$defs/endpoint/properties/data_path", "path"),
    }


@pytest.mark.parametrize("case", ["target_host", "site-uri", "defs-data_path"])
def test_CXC_PC_V03_NC_GRANT_BEARING_CONFIG(tmp_path, case):
    from wave2_helpers import fixture_copy
    edit_case, pointer, why = _nc_cases()[case]
    results = {}
    for contract in ("0.3", "0.2"):
        host, pm = make03(tmp_path / contract)
        def edit(d, c=contract):
            d["contract"] = c
            edit_case(d)
        src = fixture_copy(tmp_path, "v1", edit=edit, name=f"nc-{case}-{contract}")
        p = pm.prepare_install(src)
        results[contract] = [(a.code, a.field, a.message) for a in p.manifest.advisories]
        line = (f"config field {pointer} looks grant-bearing "
                "(structural check; not verified)")
        assert (line in p.content.text()) == (contract == "0.3")
        do_install(pm, src)                          # never refused, no extra consent step
        assert pm.state(D) == "installed" and len(host.gate_calls) == 1
    (code, field, message), = results["0.3"]
    assert code == "config-grant-bearing" and field == pointer
    assert "this config field looks grant-bearing" in message and why in message
    assert results["0.2"] == []


def test_CXC_PC_V03_NC_GRANT_BEARING_CONFIG_plain_properties_draw_none(tmp_path):
    from wave2_helpers import fixture_copy
    host, pm = make03(tmp_path)
    def edit(d):
        d["contract"] = "0.3"
        d["config_schema"]["properties"]["repeat"] = {"type": "integer"}
    p = pm.prepare_install(fixture_copy(tmp_path, "v1", edit=edit, name="plain-props"))
    assert p.manifest.advisories == ()


GRANT_TABLE = [
    # (schema, expected pointers)
    (_cs(target_host={}), ["config_schema/properties/target_host"]),
    (_cs(statePath={}), ["config_schema/properties/statePath"]),
    (_cs(**{"state.dir": {}}), ["config_schema/properties/state.dir"]),
    (_cs(**{"MQTT Topic": {}}), ["config_schema/properties/MQTT Topic"]),
    (_cs(greeting={}, repeat={}, threshold={}, hostile={}, pathology={}, Iprice={}), []),
    (_cs(site={"format": "uri"}, ip={"type": "string"}),
     ["config_schema/properties/site", "config_schema/properties/ip"]),
    (_cs(a={"type": "string", "format": "email"}), []),
    ({"type": "object", "properties": {"hosts": {"type": "array", "items": {
        "type": "object", "properties": {"url": {}}}}}},
     ["config_schema/properties/hosts/items/properties/url"]),
    ({"$defs": {"x": {"properties": {"folder": {}}}}},
     ["config_schema/$defs/x/properties/folder"]),
    ({"allOf": [{"properties": {"grant": {}}}], "if": {"properties": {"uri": {}}}},
     ["config_schema/allOf/0/properties/grant", "config_schema/if/properties/uri"]),
    # a patternProperties key is a pattern, not a name; its schema is still walked
    ({"patternProperties": {"^host$": {"properties": {"endpoint": {}}}}},
     ["config_schema/patternProperties/^host$/properties/endpoint"]),
    ({"properties": {"a": {"type": "string", "format": "uri"}, "host": {"format": "hostname"}}},
     ["config_schema/properties/a", "config_schema/properties/host"]),
    ({}, []),
    ({"type": "object", "properties": {}}, []),
]


@pytest.mark.parametrize("n", range(len(GRANT_TABLE)))
def test_CXC_PC_V03_GRANT_FREE_CONFIG_table(n):
    from compose_plugins.manifest import config_advisories
    schema, want = GRANT_TABLE[n]
    got = [a.field for a in config_advisories(schema)]
    assert sorted(got) == sorted(want) and len(set(got)) == len(got)   # one per property
    assert all(a.code == "config-grant-bearing" for a in config_advisories(schema))


def test_CXC_PC_V03_GRANT_FREE_CONFIG_name_tokens_are_whole_words():
    from compose_plugins.manifest import name_tokens
    assert name_tokens("target_host") == ["target", "host"]
    assert name_tokens("statePath") == ["state", "path"]
    assert name_tokens("hostile") == ["hostile"]
    assert name_tokens("file-Path.dir x") == ["file", "path", "dir", "x"]


def test_CXC_PC_V03_GRANT_FREE_CONFIG_hello_world_manifests_draw_no_advisory(tmp_path):
    host, pm = make03(tmp_path)
    for v in ("v1", "v2"):
        p = pm.prepare_install(pkg(tmp_path, f"hw-{v}", version=v))
        assert p.manifest.advisories == ()
    from v02_helpers import eula_package
    assert pm.prepare_install(eula_package(tmp_path, contract="0.3")).manifest.advisories == ()


def test_CXC_PC_V03_GRANT_FREE_CONFIG_never_refuses_even_with_every_grant_bearing_name(tmp_path):
    from wave2_helpers import fixture_copy
    host, pm = make03(tmp_path)
    from compose_plugins.manifest import GRANT_NAME_TOKENS
    def edit(d):
        d["contract"] = "0.3"
        for tok in GRANT_NAME_TOKENS:
            d["config_schema"]["properties"][tok] = {"type": "string"}
    p = pm.prepare_install(fixture_copy(tmp_path, "v1", edit=edit, name="allnames"))
    assert len(p.manifest.advisories) == len(GRANT_NAME_TOKENS)


# =========================================================================== #
# mutation checks of [CXC-PC-NEGATIVE-CONTROLS]: break the library in a scratch
# copy and assert the control then FAILS
# =========================================================================== #
def _mutated_copy(tmp_path, rel, old, new):
    import shutil
    dst = tmp_path / "mut" / "compose_plugins"
    shutil.copytree(PKG_ROOT / "compose_plugins", dst,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = dst / rel
    s = f.read_text()
    assert s.count(old) == 1, (rel, old, s.count(old))
    f.write_text(s.replace(old, new))
    return tmp_path / "mut"


def _run_control(root, node, basetemp):
    """Run one control test of THIS file with ``root`` first on PYTHONPATH."""
    import os
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{root}{os.pathsep}{PKG_ROOT.parent / 'composebus'}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-x",
         "--rootdir", str(PKG_ROOT), "--basetemp", str(basetemp),
         str(Path(__file__).resolve()) + "::" + node],
        capture_output=True, text=True, env=env, timeout=300, cwd=str(root))


def test_CXC_PC_V03_NC_GRANT_BEARING_CONFIG_mutation_defs_branch(tmp_path):
    """The mutation check of CXC-PC-V03-NC-GRANT-BEARING-CONFIG: remove the walk's
    $defs branch in a scratch copy and the third case then FAILS; the same control
    passes on the unmutated copy (so the failure is the mutation's)."""
    node = "test_CXC_PC_V03_NC_GRANT_BEARING_CONFIG[defs-data_path]"
    mut = _mutated_copy(tmp_path, "manifest.py", 'for key in ("$defs", "definitions"):',
                        "for key in ():")
    bad = _run_control(mut, node, tmp_path / "bt-mut")
    print(bad.stdout[-1200:])
    assert bad.returncode != 0 and "1 failed" in bad.stdout
    assert "$defs/endpoint" in bad.stdout       # the missing advisory is the failure
    good = _run_control(PKG_ROOT, node, tmp_path / "bt-ok")
    print(good.stdout[-400:])
    assert good.returncode == 0 and "1 passed" in good.stdout


def test_CXC_PC_V03_GRANT_FREE_CONFIG_build_prints_the_same_advisories(tmp_path):
    """Where: `compose-plugin build` SHOULD print the advisories of the generated config_schema."""
    from compose_plugins.derive import build_advisories
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps({"contract": "0.3", "config_schema": {
        "type": "object", "properties": {"target_host": {"type": "string"}}}}))
    assert [a.field for a in build_advisories(m)] == ["config_schema/properties/target_host"]
    m.write_text(json.dumps({"contract": "0.2", "config_schema": {
        "type": "object", "properties": {"target_host": {"type": "string"}}}}))
    assert build_advisories(m) == ()
    assert build_advisories(tmp_path / "missing.json") == ()


def test_CXC_PC_V03_RULING_UNKNOWN_CAPABILITY_TOKENS_accepted_and_shown(tmp_path):
    """A well-formed capability token that is not defined is ACCEPTED and shown as the
    plug-in's own claim; it does nothing but appear (no policy keyed on it)."""
    host, pm = make03(tmp_path)
    src = pkg(tmp_path, "unk", capabilities=["x-example", "near-miss-agent-messagin"])
    p = pm.prepare_install(src)
    assert "capabilities: x-example, near-miss-agent-messagin (declared by the plug-in; " \
           "not verified)" in p.content.text()
    assert p.content.warnings == () and p.content.granted == pm.prepare_install(
        pkg(tmp_path, "unk0")).content.granted        # a capability is not a grant
    do_install(pm, src)
    assert pm.record(D)["capabilities"] == ["near-miss-agent-messagin", "x-example"]   # sorted
