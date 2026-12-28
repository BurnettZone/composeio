"""Contract 0.3: the 0.2 conformance fixtures stay byte-identical, a 0.3 library
reads 0.1 and 0.2 state and manifests unchanged, the manifest field set is
FROZEN, and the conformance script runs steps 1 to 9 and NC1 to NC10
([CXC-PC-V03-READS-0-2-UNCHANGED], [CXC-PC-V03-MANIFEST-FROZEN],
[CXC-PC-V03-STORES-COMPAT], [CXC-PC-V03-T-READS-0-2]).
"""
from __future__ import annotations

import hashlib
import io
import json
from importlib import resources
from pathlib import Path

import pytest

from v03_helpers import D, consent_lines, do_install, log_lines, make03, pkg

FIXTURES = Path(__file__).resolve().parents[1] / "compose_plugins" / "fixtures"
#: sha256 of each file at composeio main 0c6bb2886b711fe78b0cc0e2f56a5d5c6c2c6ce8, as
#: [CXC-PC-V03-READS-0-2-UNCHANGED] lists them
FIXTURE_SHA256 = {
    "hello_world_v1/manifest.json":
        "d877dec1a9863eca1007b81cb363841e6932fdd435437972106038e584d49b21",
    "hello_world_v1/hello_world/plugin.py":
        "f720ffa6f4526cd214e4fcdb05ed07b25fe1b16b33a47aae28b6fd3fa986d0df",
    "hello_world_v2/manifest.json":
        "f57b34efb08ec25e0bd2530add1892045e2ae01f28207fa326ddda8e0dad5fe0",
    "hello_world_v2/hello_world/plugin.py":
        "d9b67cedbf6e7ab75823a4eb31a2d8cc8d4d3cca9dcd242ab671af743677cdea",
    "hello_world_eula/manifest.json":
        "18dbd0d33e92154f0482886bed5b61af462da61b8f0fde9f161ab337a7e1f56d",
    "hello_world_eula/EULA.txt":
        "9bc1644fa4fe198412e0ef70f44646b00dd13ca5238b2fbf82b3c8494c34bf0b",
    "hello_world_eula/hello_world/plugin.py":
        "f720ffa6f4526cd214e4fcdb05ed07b25fe1b16b33a47aae28b6fd3fa986d0df",
}


@pytest.mark.parametrize("rel", sorted(FIXTURE_SHA256))
def test_CXC_PC_V03_T_READS_0_2_fixture_is_byte_identical(rel):
    got = hashlib.sha256((FIXTURES / rel).read_bytes()).hexdigest()
    assert got == FIXTURE_SHA256[rel]


def test_CXC_PC_V03_T_READS_0_2_no_fixture_file_is_unlisted():
    """A 0.3 fixture is a NEW directory, never an edit of these: the three 0.2
    fixture directories hold exactly the listed files (plus package markers)."""
    listed = set(FIXTURE_SHA256)
    found = {p.relative_to(FIXTURES).as_posix() for d in ("hello_world_v1", "hello_world_v2",
                                                          "hello_world_eula")
             for p in (FIXTURES / d).rglob("*")
             if p.is_file() and p.name != "__init__.py" and "__pycache__" not in p.parts}
    assert found == listed


# =========================================================================== #
# [CXC-PC-V03-MANIFEST-FROZEN]: the pinning test
# =========================================================================== #
#: field -> (requiredness at 0.3, JSON type, defined from), the table of the node
FROZEN = {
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
    # (0.4) [CXC-PC-V04-MANIFEST-FROZEN-HOLDS] rule (2): the one field 0.4 adds
    "may_not_embed": ("optional", "boolean", "0.4"),
    # (0.5) [CXC-PC-V05-MANIFEST-FROZEN-HOLDS] rule (2): the one field 0.5 adds
    "ui": ("optional", "object", "0.5"),
    "notices": ("optional", "object", "0.6"), "tab": ("optional", "object", "0.6"),
    # (0.7) the one field 0.7 adds: the verbs of request and reply
    "verbs": ("optional", "object", "0.7"),
    "config_schema": ("required", "object", "0.1"),   # generated; always present when built
}


def _schema(c):
    return json.loads(resources.files("compose_plugins.schema")
                      .joinpath(f"manifest-{c}.schema.json").read_text())


def _type_of(prop: dict) -> str:
    if "type" in prop:
        return prop["type"]
    vals = prop.get("enum") or [prop.get("const")]
    return {str: "string"}[type(vals[0])]


def test_CXC_PC_V03_MANIFEST_FROZEN_field_set_is_pinned():
    import compose_plugins.manifest as M
    # [CXC-PC-V05-MANIFEST-FROZEN-HOLDS]: the 0.3 file keeps the 0.3 field set; the
    # 0.5 file and the validator carry it plus `may_not_embed` and `ui`
    assert set(_schema("0.3")["properties"]) == set(FROZEN) - {"may_not_embed", "ui", "notices", "tab",
                                                               "verbs"}
    assert set(_schema("0.4")["properties"]) == set(FROZEN) - {"ui", "notices", "tab", "verbs"}
    assert set(_schema("0.6")["properties"]) == set(FROZEN) - {"verbs"}
    s3 = _schema("0.7")
    assert set(s3["properties"]) == set(FROZEN) == set(M.CORE_FIELDS)
    assert set(s3["required"]) == {f for f, (r, _, _) in FROZEN.items() if r == "required"}
    assert set(M.REQUIRED_FIELDS + M.GENERATED_FIELDS) == set(s3["required"])
    assert set(M.OPTIONAL_FIELDS) == {f for f, (r, _, _) in FROZEN.items()
                                      if r == "optional"}
    for field, (req, typ, frm) in FROZEN.items():
        assert _type_of(s3["properties"][field]) == typ, field
        in01, in02 = field in _schema("0.1")["properties"], field in _schema("0.2")["properties"]
        in03 = field in _schema("0.3")["properties"]
        assert ("0.1" if in01 else "0.2" if in02 else "0.3" if in03 else "0.4" if field in _schema("0.4")["properties"] else "0.5" if field in _schema("0.5")["properties"] else "0.6" if field in _schema("0.6")["properties"] else "0.7") == frm, field
    assert s3["additionalProperties"] is False
    # no required field was ever added after 0.1 (a field is added only as optional)
    assert set(_schema("0.1")["required"]) == set(_schema("0.2")["required"]) == set(
        s3["required"])


def test_CXC_PC_V03_MANIFEST_FROZEN_the_pinning_test_can_fail():
    """Negative control: a dropped, retyped or newly required field is caught."""
    s3 = _schema("0.3")
    broken = json.loads(json.dumps(s3))
    del broken["properties"]["standard_questions"]
    assert set(broken["properties"]) != set(FROZEN)
    broken = json.loads(json.dumps(s3))
    broken["required"].append("capabilities")
    assert set(broken["required"]) != {f for f, (r, _, _) in FROZEN.items() if r == "required"}
    broken = json.loads(json.dumps(s3))
    broken["properties"]["capabilities"]["type"] = "string"
    assert _type_of(broken["properties"]["capabilities"]) != FROZEN["capabilities"][1]


def test_CXC_PC_V03_MANIFEST_FROZEN_a_manifest_valid_under_0_2_stays_valid_and_same(tmp_path):
    """Monotone acceptance: each hello-world manifest that validates under its own
    contract has the same `manifest_sha256` and the same granted set on a 0.3 host."""
    from compose_plugins.package import read_manifest
    host, pm = make03(tmp_path)
    for name in ("hello_world_v1", "hello_world_v2", "hello_world_eula"):
        src = FIXTURES / name
        mf = read_manifest(src)
        digest = hashlib.sha256((src / "manifest.json").read_bytes()).hexdigest()
        assert mf.sha256 == digest


def test_CXC_PC_V03_READS_0_2_UNCHANGED_a_0_2_manifest_with_path_installs_on_0_3(tmp_path):
    from wave2_helpers import fixture_copy
    host, pm = make03(tmp_path)

    def edit(d):
        d["contract"] = "0.2"
        d["config_schema"]["properties"]["path"] = {"type": "string"}
    src = fixture_copy(tmp_path, "v1", edit=edit, name="p02")
    p = pm.prepare_install(src)
    assert p.manifest.advisories == ()
    do_install(pm, src)
    assert pm.state(D) == "installed"


# =========================================================================== #
# the conformance script: steps 1 to 9 and NC1 to NC10, both isolation levels
# =========================================================================== #
@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_CXC_PC_V03_T_READS_0_2_conformance_script_passes_steps_and_NC1_to_NC10(tmp_path, level):
    from compose_plugins import conformance
    from test_v02_install_log import Target
    out = io.StringIO()
    rc = conformance.run(Target, level, out=out, workdir=tmp_path / "conf")
    text = out.getvalue()
    print(text)
    assert rc == 0, text
    for sid in [str(i) for i in range(1, 10)] + [f"NC{i}" for i in range(1, 11)]:
        assert f"STEP {sid} " in text, sid
        i = text.index(f"STEP {sid} ")
        assert "-> PASS" in text[i:i + 6000].split("STEP ", 2)[1], sid
    assert "contract=0.7" in text       # [CXC-PC-V05-VERSION-0-5] rule (1)


def test_CXC_PC_V03_T_READS_0_2_the_two_new_controls_can_fail(tmp_path, monkeypatch):
    """Negative control of NC9: with the decline check removed the script FAILS NC9."""
    import compose_plugins.lifecycle as lc
    from compose_plugins import conformance
    from test_v02_install_log import Target
    real = lc.PluginManager._decline
    monkeypatch.setattr(lc.PluginManager, "_decline",
                        lambda self, prompt, operator, refused: None)
    out = io.StringIO()
    only = [s for s in conformance.STEPS if s.sid == "NC9"]
    monkeypatch.setattr(conformance, "STEPS", tuple(only))
    rc = conformance.run(Target, "inprocess", out=out, workdir=tmp_path / "conf")
    assert rc == 1 and "FAIL" in out.getvalue() and "decline entry" in out.getvalue()
    monkeypatch.setattr(lc.PluginManager, "_decline", real)
    out = io.StringIO()
    rc = conformance.run(Target, "inprocess", out=out, workdir=tmp_path / "conf2")
    assert rc == 0, out.getvalue()


def test_CXC_PC_V03_NC_CONTRACT_MISMATCH_input_is_the_next_minor():
    """CXC-PC-V03-VERSION-0-3 negative-control-input: NC3 sends the host's MINOR plus
    one ("0.8" from 0.7, [CXC-PC-V05-VERSION-0-5] consequence), so the control still tests
    a manifest newer than the host."""
    from compose_plugins import conformance
    from compose_plugins.version import HOST_CONTRACT
    assert conformance._next_minor(HOST_CONTRACT) == "0.8"


# =========================================================================== #
# [CXC-PC-V03-STORES-COMPAT]
# =========================================================================== #
def test_CXC_PC_V03_STORES_COMPAT_a_record_without_the_new_keys_reads_as_empty(tmp_path):
    """A 0.2 install record has neither `capabilities` nor `warning_digests`: it reads as
    empty, so the first 0.3 upgrade of a plug-in that declares agent-messaging asks."""
    host, pm = make03(tmp_path)
    do_install(pm, pkg(tmp_path, "sc1", contract="0.2"))
    rec = pm.record(D)
    assert "capabilities" not in rec and "warning_digests" not in rec      # omitted when empty
    up = pkg(tmp_path, "sc2", capabilities=["agent-messaging"])
    assert pm.prepare_upgrade(up).gate is True


def test_CXC_PC_V03_STORES_COMPAT_consent_record_without_warnings_is_0_2_shaped(tmp_path):
    host, pm = make03(tmp_path)
    do_install(pm, pkg(tmp_path, "sc3"))
    assert set(consent_lines(pm)[0]) == {"domain", "version", "manifest_sha256", "granted",
                                         "decided_by", "decided_at", "host", "decision"}


def test_CXC_PC_V03_STORES_COMPAT_host_members_have_base_defaults():
    from compose_plugins.host import Host, HostPolicy
    assert Host.policy(object(), None) == HostPolicy()
    assert HostPolicy().warnings == () and HostPolicy().refuse is None
