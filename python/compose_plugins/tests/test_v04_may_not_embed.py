"""Contract 0.4: the one optional manifest field ``may_not_embed``
([CXC-PC-V04-MAY-NOT-EMBED], [CXC-PC-V04-VERSION-0-4],
[CXC-PC-V04-RULING-EMBED-NOT-A-CONSENT-TRIGGER], [CXC-PC-V04-READS-0-3-UNCHANGED],
[CXC-PC-V04-MANIFEST-FROZEN-HOLDS] and their tests).

One test function per test node of section 20 of spec 95, each named with the
node's id. A test function checks every row of its table and fails (non-zero) if
any row's outcome, named field or exposed value differs. Public names of the 0.4
library are imported INSIDE each test, so every test fails on its own against the
0.3 base rather than the whole file failing at collection.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from importlib import resources
from pathlib import Path

import pytest

from v03_helpers import D, consent_lines, do_install, do_upgrade, log_lines, make03, pkg, sha
from v02_helpers import web_app, wsgi

import compose_plugins as _imported_package   # noqa: E402

#: the library the tests actually import (an installed wheel, or this tree): the
#: library search and the fixture digests inspect THAT package, never a fixed path
LIB = Path(_imported_package.__file__).resolve().parent

#: sha256 of every fixture file and every earlier schema file at the 0.3 base
#: commit (bd79b21), measured with `git show bd79b21:<path> | shasum -a 256`
BASE_DIGESTS = {
    "fixtures/__init__.py": "0684a6d166169b832bbdb927c5f32cf4b397776f77517c41fe003abc953329f0",
    "fixtures/hello_world_eula/EULA.txt": "9bc1644fa4fe198412e0ef70f44646b00dd13ca5238b2fbf82b3c8494c34bf0b",
    "fixtures/hello_world_eula/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "fixtures/hello_world_eula/hello_world/__init__.py": "ff9268322da22e54cfc8db1a01bd22b065d3a299b5b2d43f5c8073063b14c360",
    "fixtures/hello_world_eula/hello_world/plugin.py": "f720ffa6f4526cd214e4fcdb05ed07b25fe1b16b33a47aae28b6fd3fa986d0df",
    "fixtures/hello_world_eula/manifest.json": "18dbd0d33e92154f0482886bed5b61af462da61b8f0fde9f161ab337a7e1f56d",
    "fixtures/hello_world_v1/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "fixtures/hello_world_v1/hello_world/__init__.py": "ff9268322da22e54cfc8db1a01bd22b065d3a299b5b2d43f5c8073063b14c360",
    "fixtures/hello_world_v1/hello_world/plugin.py": "f720ffa6f4526cd214e4fcdb05ed07b25fe1b16b33a47aae28b6fd3fa986d0df",
    "fixtures/hello_world_v1/manifest.json": "d877dec1a9863eca1007b81cb363841e6932fdd435437972106038e584d49b21",
    "fixtures/hello_world_v2/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "fixtures/hello_world_v2/hello_world/__init__.py": "ff9268322da22e54cfc8db1a01bd22b065d3a299b5b2d43f5c8073063b14c360",
    "fixtures/hello_world_v2/hello_world/plugin.py": "d9b67cedbf6e7ab75823a4eb31a2d8cc8d4d3cca9dcd242ab671af743677cdea",
    "fixtures/hello_world_v2/manifest.json": "f57b34efb08ec25e0bd2530add1892045e2ae01f28207fa326ddda8e0dad5fe0",
    "schema/__init__.py": "132d05a1ddf92fcbbb9af98e84200a22be995e48f78431b0885ab34c00a72ffc",
    "schema/manifest-0.1.schema.json": "39a3bd09eab9f0d6dad2854ea5798bb60533dd8a98ef8243dd4a271cd6abd31a",
    "schema/manifest-0.2.schema.json": "fad673171249745025a0fd4ea504509d49a6516c9ca7b2c999fe021cabecd5a9",
    "schema/manifest-0.3.schema.json": "a6d1ef546cb225a4fa76a3b52589e1bff5ee6966130591616fe057524d798284",
}

DEFINED_FROM_0_4 = "defined from contract 0.4"


def _validate(data: dict):
    """The validator alone (no install), for the same manifest dict."""
    from compose_plugins.manifest import NO_PACKAGE, validate_manifest
    return validate_manifest(copy.deepcopy(data), host="testhost",
                             section_validator=lambda s: [], package=NO_PACKAGE)


def _outcome(call) -> "tuple[bool, str]":
    from compose_plugins.errors import ManifestRefused
    try:
        call()
    except ManifestRefused as exc:
        return False, str(exc)
    return True, ""


def _shipped_manifest(src: Path) -> dict:
    return json.loads((Path(src) / "manifest.json").read_text())


# =========================================================================== #
# [CXC-PC-V04-T-MAY-NOT-EMBED-FIELD]
# =========================================================================== #
_ABSENT = object()
FIELD_ROWS = [
    # id, contract, value, must install
    ("0.4-absent", "0.4", _ABSENT, True),
    ("0.4-true", "0.4", True, True),
    ("0.4-false", "0.4", False, True),
    ("0.4-str-true", "0.4", "true", False),
    ("0.4-str-false", "0.4", "false", False),
    ("0.4-one", "0.4", 1, False),
    ("0.4-zero", "0.4", 0, False),
    ("0.4-null", "0.4", None, False),
    ("0.4-list", "0.4", [], False),
    ("0.4-object", "0.4", {}, False),
] + [(f"{c}-{v}", c, v, False) for c in ("0.1", "0.2", "0.3") for v in (True, False)]


def test_CXC_PC_V04_T_MAY_NOT_EMBED_FIELD(tmp_path):
    from compose_plugins.manifest import Manifest
    problems: "list[str]" = []
    plain_consent: "dict[str, tuple]" = {}

    def make_src(rid, contract, value):
        def edit(d):
            d["contract"] = contract
            if value is not _ABSENT:
                d["may_not_embed"] = value
        from wave2_helpers import fixture_copy
        return fixture_copy(tmp_path / rid, "v1", edit=edit, name="pkg")

    (tmp_path / "plain").mkdir()
    for rid, contract, value, ok in FIELD_ROWS:
        (tmp_path / rid).mkdir()
        src = make_src(rid, contract, value)
        data = _shipped_manifest(src)
        host, pm = make03(tmp_path / rid / "st")
        v_ok, v_text = _outcome(lambda: _validate(data))
        i_ok, i_text = _outcome(lambda: pm.prepare_install(src))
        if v_ok != i_ok:
            problems.append(f"{rid}: validator ok={v_ok} but install ok={i_ok}")
        if i_ok != ok:
            problems.append(f"{rid}: outcome ok={i_ok}, want {ok}: {i_text}")
            continue
        if not ok:
            if "may_not_embed" not in i_text:
                problems.append(f"{rid}: refusal does not name may_not_embed: {i_text}")
            if contract != "0.4" and DEFINED_FROM_0_4 not in i_text:
                problems.append(f"{rid}: refusal lacks {DEFINED_FROM_0_4!r}: {i_text}")
            assert pm.state(D) == "available"
            continue
        p = do_install(pm, src)
        want = value is True
        if p.manifest.may_not_embed is not want:
            problems.append(f"{rid}: parsed Manifest.may_not_embed={p.manifest.may_not_embed!r}")
        rec = pm.record(D)
        if Manifest(data=rec["manifest"]).may_not_embed is not want:
            problems.append(f"{rid}: installed record's Manifest.may_not_embed differs")
        # the web manager page for the installed plug-in shows the value
        _, _, app = web_app(tmp_path / rid / "web")
        # (a separate manager for the page, with the same package installed)
        pm2 = app.manager
        do_install(pm2, src)
        status, _, page = wsgi(app, "/plugins", f"/plugin/{D}")
        shown = re.search(r"may not embed: (true|false)", page)
        if not status.startswith("200") or shown is None or shown.group(1) != str(want).lower():
            problems.append(f"{rid}: web page does not show may_not_embed={want}: {status}")
        # not a grant, not a consent line, manifest_sha256 is the shipped bytes
        if p.manifest_sha256 != sha((Path(src) / "manifest.json").read_bytes()):
            problems.append(f"{rid}: manifest_sha256 is not the sha256 of the shipped bytes")
        plain_consent[rid] = (p.content.text(), tuple(p.content.granted))
    # consent content and granted identical with and without the field
    (tmp_path / "ref").mkdir()
    from wave2_helpers import fixture_copy
    ref_src = fixture_copy(tmp_path / "ref", "v1", edit=lambda d: d.update(contract="0.4"),
                           name="pkg")
    _, ref_pm = make03(tmp_path / "ref" / "st")
    ref = ref_pm.prepare_install(ref_src)
    for rid in ("0.4-absent", "0.4-true", "0.4-false"):
        got = plain_consent.get(rid)
        if got is None:
            continue
        if got != (ref.content.text(), tuple(ref.content.granted)):
            problems.append(f"{rid}: consent content or granted differs from the same manifest "
                            "without the field")
    # no library code reads may_not_embed except the validator, the schema, the
    # Manifest and the web manager page
    readers = sorted(p.name for p in LIB.glob("*.py") if "may_not_embed" in p.read_text())
    if readers != ["manifest.py", "web.py"]:
        problems.append(f"library code naming may_not_embed: {readers}")
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V04-T-VERSION-TABLE-0-4]
# =========================================================================== #
def _table_row_problems(tmp_path, row) -> "list[str]":
    """One row: the validator and the install agree with it, and a refusal has its words."""
    from wave2_helpers import fixture_copy
    rid, contract, extra, ok, words = row
    problems: "list[str]" = []
    (tmp_path / rid).mkdir()

    def edit(d, contract=contract, extra=extra, rid=rid):
        d["contract"] = contract
        d.update(copy.deepcopy(extra))
        if rid == "0.4-caps-path":
            d["config_schema"]["properties"]["path"] = {"type": "string"}
    src = fixture_copy(tmp_path / rid, "v1", edit=edit, name="pkg")
    host, pm = make03(tmp_path / rid / "st")
    v_ok, _ = _outcome(lambda: _validate(_shipped_manifest(src)))
    i_ok, text = _outcome(lambda: pm.prepare_install(src))
    if (v_ok, i_ok) != (ok, ok):
        problems.append(f"{rid}: validator ok={v_ok}, install ok={i_ok}, want {ok}: {text}")
        return problems
    for w in words:
        if w not in text:
            problems.append(f"{rid}: refusal lacks {w!r}: {text}")
    if ok:
        p = do_install(pm, src)
        if rid == "0.4-caps-path":
            adv = p.manifest.advisories
            if [(a.code, a.field) for a in adv] != [
                    ("config-grant-bearing", "config_schema/properties/path")]:
                problems.append(f"{rid}: advisories {adv!r}")
    return problems


def _table_schema_problems() -> "list[str]":
    import compose_plugins.manifest as M
    from compose_plugins.version import HOST_CONTRACT
    problems: "list[str]" = []
    # the library constant, the shipped 0.4 schema and the three earlier schema files
    shipped4 = json.loads(resources.files("compose_plugins.schema")
                          .joinpath("manifest-0.4.schema.json").read_text())
    # [CXC-PC-V05-VERSION-0-5] rule (1): the library now reports 0.7; the 0.4 file stays 0.4
    if not (HOST_CONTRACT == "0.7" and shipped4["x-compose-plugins-contract"] == "0.4"):
        problems.append(f"constant {HOST_CONTRACT!r} vs schema "
                        f"{shipped4['x-compose-plugins-contract']!r}")
    if M.schema()["x-compose-plugins-contract"] != "0.7":
        problems.append("schema() is not the 0.7 schema")
    for c in ("0.1", "0.2", "0.3"):
        got = hashlib.sha256(resources.files("compose_plugins.schema")
                             .joinpath(f"manifest-{c}.schema.json").read_bytes()).hexdigest()
        if got != BASE_DIGESTS[f"schema/manifest-{c}.schema.json"]:
            problems.append(f"manifest-{c}.schema.json changed: {got}")
    return problems


def _table_refusal_problems() -> "list[str]":
    problems: "list[str]" = []
    # the version table itself
    from compose_plugins.errors import ContractVersionRefused
    from compose_plugins.version import check_contract
    for c in ("0.0", "0.1", "0.2", "0.3", "0.4", "0.5", "0.6", "0.7"):
        check_contract(c)
    with pytest.raises(ContractVersionRefused) as ei:
        check_contract("0.8")
    if not ("contract 0.8" in str(ei.value) and "contract 0.7" in str(ei.value)):
        problems.append(f"0.8 refusal does not name both versions: {ei.value}")
    # a 0.3 library (the base commit's package, copied by the runner) refuses a
    # 0.4 manifest: checked in the 0.3 library by check_contract's own rule
    with pytest.raises(ContractVersionRefused) as ei3:
        check_contract("0.4", host_contract="0.3")
    if not ("0.4" in str(ei3.value) and "0.3" in str(ei3.value)):
        problems.append("a 0.3 host does not refuse 0.4 naming both")
    return problems


def test_CXC_PC_V04_T_VERSION_TABLE_0_4(tmp_path):
    cap = {"capabilities": ["agent-messaging"],
           "warnings": [{"id": "w", "title": "t", "text": "x"}]}
    rows = [
        # id, contract, extra, installs, words the refusal must hold
        ("0.3-plain", "0.3", {}, True, ()),
        ("0.3-embed", "0.3", {"may_not_embed": True}, False, ("may_not_embed", DEFINED_FROM_0_4)),
        ("0.4-plain", "0.4", {}, True, ()),
        ("0.4-embed", "0.4", {"may_not_embed": True}, True, ()),
        ("0.4-caps-path", "0.4", dict(cap, may_not_embed=True), True, ()),
        ("0.2-embed", "0.2", {"may_not_embed": True}, False, ("may_not_embed", DEFINED_FROM_0_4)),
        ("0.1-embed", "0.1", {"may_not_embed": True}, False, ("may_not_embed", DEFINED_FROM_0_4)),
        ("0.2-caps", "0.2", {"capabilities": ["agent-messaging"]}, False,
         ("capabilities", "defined from contract 0.3")),
        # [CXC-PC-V05-VERSION-0-5] rule (4): the refused newer MINOR is "0.8" from 0.7
        ("0.8-plain", "0.8", {}, False, ("0.8", "0.7")),
    ]
    problems = [p for row in rows for p in _table_row_problems(tmp_path, row)]
    problems += _table_schema_problems() + _table_refusal_problems()
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V04-T-EMBED-NO-CONSENT]
# =========================================================================== #
NET = {"permissions": {"network": [{"direction": "outbound", "target": "any",
                                    "purpose": "fetches things"}]}}


def test_CXC_PC_V04_T_EMBED_NO_CONSENT(tmp_path):
    from compose_plugins.manifest import Manifest
    problems: "list[str]" = []

    def scenario(name, first, second, want_calls, want_value):
        host, pm = make03(tmp_path / name)
        spy = host.gate_calls
        v1 = pkg(tmp_path / name, "v1", contract=first[0], **first[1])
        do_install(pm, v1)
        if len(spy) != 1:
            problems.append(f"{name}: install called the gate {len(spy)} times")
        consent0, log0 = len(consent_lines(pm)), len(log_lines(pm))
        v2 = pkg(tmp_path / name, "v2", contract=second[0], version_str="1.0.1", **second[1])
        before = len(spy)
        do_upgrade(pm, v2)
        calls = len(spy) - before
        if calls != want_calls:
            problems.append(f"{name}: upgrade called the gate {calls} times, want {want_calls}")
        if want_calls == 0 and len(consent_lines(pm)) != consent0:
            problems.append(f"{name}: a flag-only upgrade wrote a consent line")
        if len(log_lines(pm)) <= log0 or log_lines(pm)[-1]["event"] != "upgrade":
            problems.append(f"{name}: the upgrade appended no lifecycle entry")
        got = Manifest(data=pm.record(D)["manifest"]).may_not_embed
        if got is not want_value:
            problems.append(f"{name}: Manifest.may_not_embed={got!r}, want {want_value}")

    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir(), (tmp_path / "c").mkdir()
    (tmp_path / "d").mkdir(), (tmp_path / "e").mkdir()
    scenario("a", ("0.4", {}), ("0.4", {"may_not_embed": True}), 0, True)
    scenario("b", ("0.4", {}), ("0.4", {"may_not_embed": False}), 0, False)
    scenario("c", ("0.4", {"may_not_embed": True}), ("0.4", {"may_not_embed": False}), 0, False)
    scenario("d", ("0.3", {}), ("0.4", {"may_not_embed": True}), 0, True)
    scenario("e", ("0.4", {}), ("0.4", dict(NET, may_not_embed=True)), 1, True)
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V04-T-READS-0-3] and [CXC-PC-V04-MANIFEST-FROZEN-HOLDS]
# =========================================================================== #
#: field -> (requiredness, JSON type, defined from): the 20 fields of the 0.3 table
#: plus may_not_embed (21), as a literal ([CXC-PC-V04-MANIFEST-FROZEN-HOLDS])
FROZEN_0_4 = {
    "contract": ("required", "string", "0.1"), "domain": ("required", "string", "0.1"),
    "name": ("required", "string", "0.1"), "version": ("required", "string", "0.1"),
    "description": ("required", "string", "0.1"), "documentation": ("required", "string", "0.1"),
    "requirements": ("required", "array", "0.1"), "run": ("required", "object", "0.1"),
    "hosts": ("required", "object", "0.1"),
    "issue_tracker": ("optional", "string", "0.1"), "codeowners": ("optional", "array", "0.1"),
    "isolation_floor": ("optional", "string", "0.1"), "bus": ("optional", "object", "0.1"),
    "standard_questions": ("optional", "string", "0.1"),
    "permissions": ("optional", "object", "0.1"),
    "license": ("optional", "string", "0.2"), "eula": ("optional", "string", "0.2"),
    "capabilities": ("optional", "array", "0.3"), "warnings": ("optional", "array", "0.3"),
    "may_not_embed": ("optional", "boolean", "0.4"),
    "config_schema": ("required", "object", "0.1"),
}


def _schema(c) -> dict:
    return json.loads(resources.files("compose_plugins.schema")
                      .joinpath(f"manifest-{c}.schema.json").read_text())


def _type_of(prop: dict) -> str:
    if "type" in prop:
        return prop["type"]
    vals = prop.get("enum") or [prop.get("const")]
    return {str: "string"}[type(vals[0])]


def _core04(M):
    # [CXC-PC-V05-MANIFEST-FROZEN-HOLDS] rule (2): the validator now also carries `ui`,
    # the one field 0.5 adds; this 0.4 pin is on the 0.4 field set without it
    return tuple(f for f in M.CORE_FIELDS if f not in ("ui", "notices", "tab", "verbs"))


def _opt04(M):
    return tuple(f for f in M.OPTIONAL_FIELDS if f not in ("ui", "notices", "tab", "verbs"))


def _check_pinned(s4: dict, validator_core, validator_optional, validator_required) -> "list[str]":
    bad = []
    if set(s4["properties"]) != set(FROZEN_0_4) or set(validator_core) != set(FROZEN_0_4):
        bad.append("field set differs")
    if set(s4["required"]) != {f for f, (r, _, _) in FROZEN_0_4.items() if r == "required"}:
        bad.append("required set differs")
    if set(validator_optional) != {f for f, (r, _, _) in FROZEN_0_4.items() if r == "optional"}:
        bad.append("validator optional set differs")
    for field, (_, typ, _) in FROZEN_0_4.items():
        if field in s4["properties"] and _type_of(s4["properties"][field]) != typ:
            bad.append(f"{field} retyped")
    return bad


def test_CXC_PC_V04_MANIFEST_FROZEN_HOLDS_field_set_is_pinned():
    import compose_plugins.manifest as M
    assert len(FROZEN_0_4) == 21
    s4 = _schema("0.4")
    assert _check_pinned(s4, _core04(M), _opt04(M), M.REQUIRED_FIELDS) == []
    assert s4["additionalProperties"] is False
    # the shipped 0.4 schema equals the generated one
    assert (resources.files("compose_plugins.schema").joinpath("manifest-0.4.schema.json")
            .read_text() == M.render_schema_file("0.4"))
    # no required field was ever added after 0.1
    assert set(_schema("0.1")["required"]) == set(_schema("0.2")["required"]) == set(
        _schema("0.3")["required"]) == set(s4["required"])
    # negative control: a dropped, retyped or newly required field is caught
    broken = copy.deepcopy(s4)
    del broken["properties"]["standard_questions"]
    assert _check_pinned(broken, _core04(M), _opt04(M), M.REQUIRED_FIELDS)
    broken = copy.deepcopy(s4)
    broken["required"].append("may_not_embed")
    assert _check_pinned(broken, _core04(M), _opt04(M), M.REQUIRED_FIELDS)
    broken = copy.deepcopy(s4)
    broken["properties"]["may_not_embed"]["type"] = "string"
    assert _check_pinned(broken, _core04(M), _opt04(M), M.REQUIRED_FIELDS)


def _frozen_file_problems() -> "list[str]":
    from compose_plugins.version import HOST_CONTRACT
    problems: "list[str]" = []
    # every fixture file and earlier schema file equals its digest at the 0.3 base
    for rel, want in BASE_DIGESTS.items():
        got = hashlib.sha256((LIB / rel).read_bytes()).hexdigest()
        if got != want:
            problems.append(f"{rel}: {got} != base {want}")
    # nothing was added to the fixture directories of the 0.3 suite
    on_disk = sorted(p.relative_to(LIB).as_posix() for p in (LIB / "fixtures").rglob("*")
                     if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    extra = [p for p in on_disk if p not in BASE_DIGESTS]
    if extra:
        problems.append(f"files added under fixtures/: {extra}")
    if HOST_CONTRACT != "0.7":      # [CXC-PC-V05-VERSION-0-5] rule (1)
        problems.append(f"HOST_CONTRACT is {HOST_CONTRACT!r}")
    return problems


def _plain_manifest_problems(tmp_path) -> "list[str]":
    from wave2_helpers import fixture_copy
    problems: "list[str]" = []
    # the same manifest of contract 0.1, 0.2 or 0.3 reads on a 0.4 host as before:
    # same granted set, manifest_sha256 of the shipped bytes, no may_not_embed
    for contract in ("0.1", "0.2", "0.3"):
        (tmp_path / contract).mkdir()
        src = fixture_copy(tmp_path / contract, "v1",
                           edit=lambda d, c=contract: d.update(contract=c), name="pkg")
        host, pm = make03(tmp_path / contract / "st")
        p = do_install(pm, src)
        if p.manifest.may_not_embed is not False:
            problems.append(f"{contract}: may_not_embed is not False")
        if p.manifest_sha256 != sha((src / "manifest.json").read_bytes()):
            problems.append(f"{contract}: manifest_sha256 changed")
        if contract == "0.3" and p.manifest.advisories != ():
            problems.append("0.3 plain manifest drew an advisory")
    return problems


def _path_and_caps_problems(tmp_path) -> "list[str]":
    from wave2_helpers import fixture_copy
    problems: "list[str]" = []
    # a 0.3 manifest whose config_schema has a property named `path` carries the
    # same advisory on a 0.4 host as under 0.3 (the 0.3 features apply to 0.3 and later)
    (tmp_path / "path").mkdir()
    src = fixture_copy(tmp_path / "path", "v1", name="pkg", edit=lambda d: (
        d.update(contract="0.3"), d["config_schema"]["properties"].update(path={"type": "string"})))
    host, pm = make03(tmp_path / "path" / "st")
    adv = pm.prepare_install(src).manifest.advisories
    if [(a.code, a.field) for a in adv] != [("config-grant-bearing",
                                              "config_schema/properties/path")]:
        problems.append(f"0.3 `path` advisory under a 0.4 host: {adv!r}")
    # the 0.3 features (capabilities, warnings) are valid under 0.4 and refused under 0.2
    (tmp_path / "caps").mkdir()
    src = fixture_copy(tmp_path / "caps", "v1", name="pkg", edit=lambda d: d.update(
        contract="0.4", capabilities=["agent-messaging"],
        warnings=[{"id": "w", "title": "t", "text": "x"}]))
    host, pm = make03(tmp_path / "caps" / "st")
    p = pm.prepare_install(src)
    if p.manifest.capabilities != ("agent-messaging",):
        problems.append("0.4 manifest lost its capabilities")
    return problems


def test_CXC_PC_V04_T_READS_0_3(tmp_path):
    problems = (_frozen_file_problems()
                + _plain_manifest_problems(tmp_path)
                + _path_and_caps_problems(tmp_path))
    assert not problems, "\n".join(problems)
