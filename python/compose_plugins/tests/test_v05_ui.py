"""Contract 0.5: the one optional manifest field ``ui``
([CXC-PC-V05-UI], [CXC-PC-V05-HOST-SECTION-AGREEMENT], [CXC-PC-V05-EMBED-ATTACHES],
[CXC-PC-V05-UI-NOT-A-CONSENT-TRIGGER], [CXC-PC-V05-VERSION-0-5],
[CXC-PC-V05-READS-0-4-UNCHANGED], [CXC-PC-V05-MANIFEST-FROZEN-HOLDS] and their tests).

One test function per test node of section 21 of spec 95, each named with the node's
id. A test function checks every row of its table and fails (non-zero) if any row's
outcome, named field or exposed value differs. Public names of the 0.5 library are
imported INSIDE each test, so every test fails on its own against the 0.4 base rather
than the whole file failing at collection.

Reading of [CXC-PC-V05-HOST-SECTION-AGREEMENT] built here: the installing host
compares ONLY ITS OWN host section (the one passed to its section validator) with the
core ``ui``; a foreign host's section is not read.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import socket
import subprocess
from importlib import resources
from pathlib import Path

import pytest

from v03_helpers import D, consent_lines, do_install, do_upgrade, log_lines, make03, pkg, sha, snapshot
from v02_helpers import web_app, wsgi

import compose_plugins as _imported_package   # noqa: E402

#: the library the tests actually import (an installed wheel, or this tree): the
#: library search and the fixture digests inspect THAT package, never a fixed path
LIB = Path(_imported_package.__file__).resolve().parent

#: sha256 of every fixture file and every earlier schema file at the 0.4 base
#: commit (028cb649), measured with `git show 028cb649:<path> | shasum -a 256`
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
    "schema/manifest-0.4.schema.json": "2374bdf97372d96dedbd0bdbab80781ee42b366f759fcfeed7a0d466537b8708",
}

DEFINED_FROM_0_5 = "defined from contract 0.5"
_ABSENT = object()
A2 = {"port_arg": "--port {port}", "ui_path": "/"}


def permissive_stub_section_validator(section):
    """The named permissive stub host's section validator: it accepts every section
    and refuses nothing (the in-tree ComposeIO validator refuses any non-empty
    section, which would hide the agreement rows S3 and D2)."""
    return []


def _validate(data: dict, host: str = "testhost", section_validator=None):
    """The validator alone (no install), for the same manifest dict."""
    from compose_plugins.manifest import NO_PACKAGE, validate_manifest
    return validate_manifest(copy.deepcopy(data), host=host,
                             section_validator=section_validator
                             or permissive_stub_section_validator,
                             package=NO_PACKAGE)


def _outcome(call) -> "tuple[bool, str, list[str]]":
    from compose_plugins.errors import ManifestRefused
    try:
        call()
    except ManifestRefused as exc:
        return False, str(exc), list(exc.fields)
    return True, "", []


def _shipped_manifest(src: Path) -> dict:
    return json.loads((Path(src) / "manifest.json").read_text())


def _fixture(tmp, name, contract="0.5", ui=_ABSENT, extra=None, hosts_edit=None):
    from wave2_helpers import fixture_copy

    def edit(d):
        d["contract"] = contract
        if ui is not _ABSENT:
            d["ui"] = copy.deepcopy(ui)
        d.update(copy.deepcopy(extra or {}))
        if hosts_edit is not None:
            hosts_edit(d["hosts"])
    Path(tmp).mkdir(parents=True, exist_ok=True)
    return fixture_copy(Path(tmp), "v1", edit=edit, name=name)


# =========================================================================== #
# [CXC-PC-V05-T-UI-FIELD]
# =========================================================================== #
def _with(base: dict, **kw) -> dict:
    out = copy.deepcopy(base)
    for k, v in kw.items():
        if v is _ABSENT:
            out.pop(k, None)
        else:
            out[k] = v
    return out


PORT = {"ui.port_arg"}
UIP = {"ui.ui_path"}
HLTH = {"ui.health_path"}
#: id, contract, ui value, extra manifest keys, installs, exact refusal fields
UI_ROWS = [
    ("A1", "0.5", _ABSENT, {}, True, set()),
    ("A2", "0.5", A2, {}, True, set()),
    ("A3", "0.5", _with(A2, port_arg=["--port", "{port}"]), {}, True, set()),
    ("A4", "0.5", _with(A2, port_arg=["--port={port}"]), {}, True, set()),
    ("A5", "0.5", _with(A2, port_arg="--port={port} --quiet"), {}, True, set()),
    ("A6", "0.5", _with(A2, health_path="/healthz"), {}, True, set()),
    ("A7", "0.5", _with(A2, ui_path="/app/index.html"), {}, True, set()),
    ("A8", "0.5", A2, {"may_not_embed": True}, True, set()),
    # a tab is a token separator ([CXC-PC-V05-UI] rule (6))
    ("A9-tab", "0.5", _with(A2, port_arg="--port\t{port}"), {}, True, set()),
] + [(f"R1-{c}", c, A2, {}, False, {"ui"}) for c in ("0.1", "0.2", "0.3", "0.4")
] + [(f"R2-{i}", "0.5", v, {}, False, {"ui"}) for i, v in enumerate((None, [], "x", True, 1))
] + [
    # rule (3): the value of ui is NOT checked in a manifest that states 0.1 to 0.4
    ("R1b-0.1", "0.1", {"bogus": 1}, {}, False, {"ui"}),
    ("R1b-0.2", "0.2", {"bogus": 1}, {}, False, {"ui"}),
    ("R1b-0.3", "0.3", {"bogus": 1}, {}, False, {"ui"}),
    ("R1b-0.4", "0.4", {"bogus": 1}, {}, False, {"ui"}),
    ("R1b-0.4-null", "0.4", None, {}, False, {"ui"}),
    ("R3", "0.5", {}, {}, False, PORT | UIP),
    ("R4", "0.5", _with(A2, port_arg=_ABSENT), {}, False, PORT),
    ("R5", "0.5", _with(A2, ui_path=_ABSENT), {}, False, UIP),
] + [(f"R6-{i}", "0.5", _with(A2, port_arg=v), {}, False, PORT) for i, v in enumerate(
    ("--port 8080", ["--port", "8080"], "--port {PORT}", "--port { port }"))
] + [(f"R7-{i}", "0.5", _with(A2, port_arg=v), {}, False, PORT) for i, v in enumerate(
    ("", "   ", [], [""], [1], [None], None, 5, {}))
] + [(f"R8-{i}", "0.5", _with(A2, ui_path=v), {}, False, UIP) for i, v in enumerate(
    ("ui", "", 5, None, []))
] + [(f"R9-{i}", "0.5", _with(A2, health_path=v), {}, False, HLTH) for i, v in enumerate(
    ("healthz", "", 5, None))
] + [
    ("R10-title", "0.5", _with(A2, title="x"), {}, False, {"ui.title"}),
    ("R10-Port_Arg", "0.5", {"Port_Arg": "--port {port}", "ui_path": "/"}, {}, False,
     {"ui.Port_Arg", "ui.port_arg"}),
]


def test_CXC_PC_V05_T_UI_FIELD(tmp_path, monkeypatch):
    import html
    from compose_plugins.manifest import Manifest
    problems: "list[str]" = []
    spy_log: "list[str]" = []
    from compose_plugins.manifest import ui_port_arg_tokens
    if ui_port_arg_tokens("--a\t{port}  --b") != ["--a", "{port}", "--b"]:
        problems.append("a tab and a space do not both split a port_arg string")
    for rid, contract, ui, extra, ok, want_fields in UI_ROWS:
        src = _fixture(tmp_path / rid, "pkg", contract, ui, extra)
        data = _shipped_manifest(src)
        host, pm = make03(tmp_path / rid / "st")
        v_ok, v_text, v_fields = _outcome(lambda: _validate(data))
        i_ok, i_text, i_fields = _outcome(lambda: pm.prepare_install(src))
        if v_ok != i_ok:
            problems.append(f"{rid}: validator ok={v_ok} but install ok={i_ok}")
        if i_ok != ok:
            problems.append(f"{rid}: outcome ok={i_ok}, want {ok}: {i_text}")
            continue
        if not ok:
            if set(i_fields) != want_fields or set(v_fields) != want_fields:
                problems.append(f"{rid}: refusal fields {sorted(i_fields)} (validator "
                                f"{sorted(v_fields)}), want {sorted(want_fields)}")
            if rid.startswith("R1-") and DEFINED_FROM_0_5 not in i_text:
                problems.append(f"{rid}: refusal lacks {DEFINED_FROM_0_5!r}: {i_text}")
            if pm.state(D) != "available":
                problems.append(f"{rid}: refused but state is {pm.state(D)}")
            continue
        # accepted: install, then read the parsed Manifest and the page
        p = do_install(pm, src)
        declared = ui if ui is not _ABSENT else None
        got = p.manifest.ui
        if got != declared or json.dumps(got, sort_keys=True) != json.dumps(declared, sort_keys=True):
            problems.append(f"{rid}: Manifest.ui={got!r}, want {declared!r}")
        if declared is None and got is not None:
            problems.append(f"{rid}: absent ui must report None")
        if got is not None:
            got["port_arg"] = "mutated"          # a copy: the manifest must not change
            if p.manifest.ui != declared:
                problems.append(f"{rid}: Manifest.ui is not a copy")
        rec = pm.record(D)
        if Manifest(data=rec["manifest"]).ui != declared:
            problems.append(f"{rid}: installed record's Manifest.ui differs")
        _, _, app = web_app(tmp_path / rid / "web")
        do_install(app.manager, src)
        status, _, page = wsgi(app, "/plugins", f"/plugin/{D}")
        m = re.search(r"<p class='ui'>ui: (.*?)</p>", page)
        shown = html.unescape(m.group(1)) if m else None
        if not status.startswith("200") or shown is None:
            problems.append(f"{rid}: web page does not show ui: {status}")
        elif declared is None:
            if shown != "none declared":
                problems.append(f"{rid}: page shows {shown!r} for an absent ui")
        else:
            for k in ("port_arg", "ui_path", "health_path"):
                want = (f"{k}: {json.dumps(declared[k])}" if k in declared
                        else f"{k}: none declared")
                if want not in shown:
                    problems.append(f"{rid}: page lacks {want!r}: {shown!r}")
        if p.manifest_sha256 != sha((Path(src) / "manifest.json").read_bytes()):
            problems.append(f"{rid}: manifest_sha256 is not the sha256 of the shipped bytes")
        # consent content and granted are identical with and without ui
        ref_src = _fixture(tmp_path / rid / "ref", "pkg", contract, _ABSENT, extra)
        _, ref_pm = make03(tmp_path / rid / "ref" / "st")
        ref = ref_pm.prepare_install(ref_src)
        if (p.content.text(), tuple(p.content.granted)) != (ref.content.text(),
                                                            tuple(ref.content.granted)):
            problems.append(f"{rid}: consent content or granted differs from the same "
                            "manifest without ui")
        if rid == "A8" and not (got is not None and p.manifest.may_not_embed is True):
            problems.append("A8: ui and may_not_embed are not reported together")
    # no socket and no process while validating, installing and rendering a ui row
    src = _fixture(tmp_path / "spy", "pkg", "0.5", A2)

    def _no_socket(*a, **k):
        spy_log.append("socket")
        raise AssertionError("a socket was created")

    class _NoPopen:
        def __init__(self, *a, **k):
            spy_log.append("process")
            raise AssertionError("a process was created")
    host, pm = make03(tmp_path / "spy" / "st")
    _, _, app = web_app(tmp_path / "spy" / "web")
    monkeypatch.setattr(socket, "socket", _no_socket)
    monkeypatch.setattr(subprocess, "Popen", _NoPopen)
    _validate(_shipped_manifest(src))
    do_install(pm, src)
    do_install(app.manager, src)
    wsgi(app, "/plugins", f"/plugin/{D}")
    monkeypatch.undo()
    if spy_log:
        problems.append(f"sockets or processes were created: {spy_log}")
    # no library code reads ui except the validator, the schema, the Manifest, the
    # web manager page and the agreement check (all in manifest.py and web.py)
    pat = re.compile(r"""["']ui["']|\.ui\b|\bui_path\b|\bport_arg\b|\bhealth_path\b""")
    readers = sorted(p.name for p in LIB.glob("*.py") if pat.search(p.read_text()))
    # (+ consent.py and lifecycle.py: the reads of [CXC-PC-V05-UI-EXPOSURE], the consent
    # line, the change predicate, the record key; and, from spec 95 r30, runner.py: it reads
    # `port_arg` to recover the port, [CXC-PC-V05-UI-PROCESS], and `ui_state` is in lifecycle.py)
    if readers != ["consent.py", "lifecycle.py", "manifest.py", "runner.py", "web.py"]:
        problems.append(f"library code naming ui: {readers}")
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V05-T-HOST-SECTION-AGREEMENT]
# =========================================================================== #
UI3 = {"port_arg": "--port {port}", "ui_path": "/ui", "health_path": "/health"}
#: id, contract, ui, composeio section, gnomon section, then the refusal fields the
#: validator must give when installing AS composeio and AS gnomon (None = accepted).
#: Only the installing host's OWN section is compared (the narrowed rule).
AGREE_ROWS = [
    ("S1", "0.5", UI3, {}, {}, None, None),
    ("S2", "0.5", UI3, {}, {"ui_path": "/ui"}, None, None),
    ("S3", "0.5", UI3, {"ui_path": "/ui"}, {}, None, None),
    ("S4", "0.5", UI3, {}, {"port_arg": ["--port", "{port}"]}, None, None),
    ("S5", "0.5", UI3, {}, {"health_path": "/health"}, None, None),
    ("D1", "0.5", UI3, {}, {"ui_path": "/app"}, None, ["hosts.gnomon.ui_path"]),
    ("D2", "0.5", UI3, {"ui_path": "/app"}, {}, ["hosts.composeio.ui_path"], None),
    ("D3", "0.5", UI3, {}, {"port_arg": ["--listen", "{port}"]}, None, ["hosts.gnomon.port_arg"]),
    ("D4", "0.5", UI3, {}, {"health_path": "/healthz"}, None, ["hosts.gnomon.health_path"]),
    ("D5", "0.5", UI3, {}, {"port_arg": 5}, None, ["hosts.gnomon.port_arg"]),
    ("D6", "0.5", UI3, {}, {"ui_path": "/app", "health_path": "/healthz"}, None,
     ["hosts.gnomon.ui_path", "hosts.gnomon.health_path"]),
    ("E1", "0.5", _with(UI3, health_path=_ABSENT), {}, {"health_path": "/anything"}, None, None),
    ("E2", "0.5", _ABSENT, {}, {"port_arg": "anything"}, None, None),
    ("E3a", "0.4", _ABSENT, {}, {"ui_path": "/app"}, None, None),
    # E3 corrected: a 0.4 manifest with an INVALID ui and an own-section disagreement is
    # refused naming EXACTLY ui: the value is not checked, nothing is compared
    ("E3", "0.4", {"bogus": 1, "ui_path": "/ui"}, {"ui_path": "/app"}, {"ui_path": "/app"},
     ["ui"], ["ui"]),
    ("E3b", "0.4", UI3, {"ui_path": "/app"}, {"ui_path": "/app"}, ["ui"], ["ui"]),
    ("E4", "0.5", UI3, {}, {"ui_pathx": "/other"}, None, None),
    ("E5", "0.5", UI3, {}, "a string", None, None),
    ("E6", "0.5", _with(UI3, ui_path=_ABSENT), {}, {"ui_path": "/app"},
     ["ui.ui_path"], ["ui.ui_path"]),
    # E6b: own port_arg differs while ui is invalid: only the ui refusal is reported
    ("E6b", "0.5", {"port_arg": "--port {port}"}, {}, {"port_arg": ["--listen", "{port}"]},
     ["ui.ui_path"], ["ui.ui_path"]),
    # tab splitting inside agreement: a tab-separated core string equals the split list
    ("S6-tab", "0.5", _with(UI3, port_arg="--port\t{port}"), {}, {"port_arg": ["--port", "{port}"]},
     None, None),
    ("D7-tab", "0.5", _with(UI3, port_arg="--port\t{port}"), {}, {"port_arg": ["--port\t{port}"]},
     None, ["hosts.gnomon.port_arg"]),
]


def _agree_data(contract, ui, comp, gno):
    src_data = json.loads((Path(_imported_package.__file__).parent / "fixtures"
                           / "hello_world_v1" / "manifest.json").read_text())
    src_data["contract"] = contract
    if ui is not _ABSENT:
        src_data["ui"] = copy.deepcopy(ui)
    src_data["hosts"] = {"composeio": copy.deepcopy(comp), "gnomon": copy.deepcopy(gno)}
    return src_data


def test_CXC_PC_V05_T_HOST_SECTION_AGREEMENT(tmp_path):
    """Every row runs against the named permissive stub host
    (`permissive_stub_section_validator` for the `composeio` and `gnomon` validator
    rows; the test host, whose section validator also accepts everything, for the
    install rows). It is NOT the in-tree ComposeIO section validator, which refuses
    any non-empty section and so cannot show rows S3 and D2."""
    problems: "list[str]" = []
    for rid, contract, ui, comp, gno, want_comp, want_gno in AGREE_ROWS:
        data = _agree_data(contract, ui, comp, gno)
        for host, want in (("composeio", want_comp), ("gnomon", want_gno)):
            ok, text, fields = _outcome(lambda: _validate(data, host=host))
            # [CXC-PC-V05-HOST-SECTION-AGREEMENT] rule (7): the check adds no call to
            # the section validator, and no foreign section is ever handed to it
            seen, seen_ref = [], []
            _outcome(lambda: _validate(data, host=host,
                                       section_validator=lambda s: seen.append(s) or []))
            ref_data = {k: v for k, v in data.items() if k != "ui"}
            _outcome(lambda: _validate(ref_data, host=host,
                                       section_validator=lambda s: seen_ref.append(s) or []))
            if seen != seen_ref or len(seen) != 1:
                problems.append(f"{rid} as {host}: section validator calls differ "
                                f"with and without ui: {seen} vs {seen_ref}")
            if want is None:
                if not ok:
                    problems.append(f"{rid} as {host}: refused, want accepted: {text}")
                continue
            if ok:
                problems.append(f"{rid} as {host}: accepted, want refused with {want}")
                continue
            if sorted(fields) != sorted(want):
                problems.append(f"{rid} as {host}: fields {sorted(fields)}, want {sorted(want)}")
            for f in want:
                if f.startswith("hosts."):
                    _, who, key = f.split(".")
                    if who != host or f"ui.{key}" not in text or who not in text:
                        problems.append(f"{rid} as {host}: text does not name ui.{key} "
                                        f"and host {who}: {text}")
    # the same through install, with the installing host's own section (testhost):
    # a refused row leaves the state root byte for byte unchanged and writes no
    # consent record and no log line; a foreign section that differs is never read
    def own(section):
        return lambda hosts: hosts.__setitem__("testhost", section)

    def foreign(section):
        return lambda hosts: hosts.__setitem__("gnomon", section)
    install_rows = [
        ("own-same", UI3, own({"ui_path": "/ui", "port_arg": ["--port", "{port}"],
                               "health_path": "/health"}), None),
        ("own-different-path", UI3, own({"ui_path": "/app"}), ["hosts.testhost.ui_path"]),
        ("own-different-port", UI3, own({"port_arg": ["--listen", "{port}"]}),
         ["hosts.testhost.port_arg"]),
        ("own-two", UI3, own({"ui_path": "/app", "health_path": "/healthz"}),
         ["hosts.testhost.ui_path", "hosts.testhost.health_path"]),
        ("own-key-core-lacks", _with(UI3, health_path=_ABSENT), own({"health_path": "/x"}), None),
        ("foreign-different", UI3, foreign({"ui_path": "/app", "port_arg": "no", "health_path": "x"}),
         None),
    ]
    for rid, ui, edit, want in install_rows:
        src = _fixture(tmp_path / rid, "pkg", "0.5", ui, hosts_edit=edit)
        host, pm = make03(tmp_path / rid / "st")
        before = snapshot(host.state_root)
        ok, text, fields = _outcome(lambda: pm.prepare_install(src))
        if want is None:
            if not ok:
                problems.append(f"install {rid}: refused: {text}")
            else:
                do_install(pm, src)
            continue
        if ok or sorted(fields) != sorted(want):
            problems.append(f"install {rid}: ok={ok} fields={fields}, want {want}")
        if snapshot(host.state_root) != before:
            problems.append(f"install {rid}: the state root changed on a refusal")
        if consent_lines(pm) or log_lines(pm):
            problems.append(f"install {rid}: a refusal wrote a consent or log line")
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V05-T-UI-NO-CONSENT]
# =========================================================================== #
NET = {"permissions": {"network": [{"direction": "outbound", "target": "any",
                                    "purpose": "fetches things"}]}}


def test_CXC_PC_V05_T_UI_NO_CONSENT(tmp_path):
    from compose_plugins.manifest import Manifest
    problems: "list[str]" = []

    def scenario(name, first, second, want_calls, want_ui):
        (tmp_path / name).mkdir()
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
            problems.append(f"{name}: a ui-only upgrade wrote a consent line")
        if len(log_lines(pm)) <= log0 or log_lines(pm)[-1]["event"] != "upgrade":
            problems.append(f"{name}: the upgrade appended no lifecycle entry")
        got = Manifest(data=pm.record(D)["manifest"]).ui
        if got != want_ui:
            problems.append(f"{name}: Manifest.ui={got!r}, want {want_ui!r}")

    scenario("U1", ("0.5", {}), ("0.5", {"ui": A2}), 0, A2)
    scenario("U2", ("0.5", {"ui": A2}), ("0.5", {"ui": _with(A2, ui_path="/other")}), 0,
             _with(A2, ui_path="/other"))
    scenario("U3", ("0.5", {"ui": A2}), ("0.5", {"ui": _with(A2, port_arg="--p {port}")}), 0,
             _with(A2, port_arg="--p {port}"))
    scenario("U4", ("0.5", {"ui": A2}), ("0.5", {"ui": _with(A2, health_path="/h")}), 0,
             _with(A2, health_path="/h"))
    scenario("U5", ("0.5", {"ui": A2}), ("0.5", {}), 0, None)
    scenario("U6", ("0.4", {}), ("0.5", {"ui": A2}), 0, A2)
    scenario("C1", ("0.5", {}), ("0.5", dict(NET, ui=A2)), 1, A2)
    scenario("C2", ("0.5", {}), ("0.5", {"ui": A2, "capabilities": ["agent-messaging"]}), 1, A2)
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V05-T-VERSION-TABLE-0-5]
# =========================================================================== #
def _table_row_problems(tmp_path, row) -> "list[str]":
    """One row: the validator and the install agree with it, and a refusal has its words."""
    from wave2_helpers import fixture_copy
    rid, contract, ui, extra, ok, words = row
    problems: "list[str]" = []
    (tmp_path / rid).mkdir()

    def edit(d, contract=contract, ui=ui, extra=extra, rid=rid):
        d["contract"] = contract
        if ui is not _ABSENT:
            d["ui"] = copy.deepcopy(ui)
        d.update(copy.deepcopy(extra))
        if rid == "0.5-all":
            d["config_schema"]["properties"]["path"] = {"type": "string"}
    src = fixture_copy(tmp_path / rid, "v1", edit=edit, name="pkg")
    host, pm = make03(tmp_path / rid / "st")
    v_ok, _, _ = _outcome(lambda: _validate(_shipped_manifest(src)))
    i_ok, text, _ = _outcome(lambda: pm.prepare_install(src))
    if (v_ok, i_ok) != (ok, ok):
        problems.append(f"{rid}: validator ok={v_ok}, install ok={i_ok}, want {ok}: {text}")
        return problems
    for w in words:
        if w not in text:
            problems.append(f"{rid}: refusal lacks {w!r}: {text}")
    if ok:
        p = do_install(pm, src)
        if rid == "0.5-all":
            adv = p.manifest.advisories
            if [(a.code, a.field) for a in adv] != [
                    ("config-grant-bearing", "config_schema/properties/path")]:
                problems.append(f"{rid}: advisories {adv!r}")
    return problems


def _table_schema_problems() -> "list[str]":
    import compose_plugins.manifest as M
    from compose_plugins.version import HOST_CONTRACT
    problems: "list[str]" = []
    # the library constant, the shipped schema and the four earlier schema files
    shipped5 = json.loads(resources.files("compose_plugins.schema")
                          .joinpath("manifest-0.5.schema.json").read_text())
    if not (HOST_CONTRACT == "0.7" and shipped5["x-compose-plugins-contract"] == "0.5"):
        problems.append(f"constant {HOST_CONTRACT!r} vs schema "
                        f"{shipped5['x-compose-plugins-contract']!r}")
    if M.schema()["x-compose-plugins-contract"] != "0.7":
        problems.append("schema() is not the 0.7 schema")
    if "ui" not in shipped5["properties"]:
        problems.append("the 0.5 schema has no ui property")
    for c in ("0.1", "0.2", "0.3", "0.4"):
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
    # a 0.4 library refuses a 0.5 manifest by the same rule, naming both
    with pytest.raises(ContractVersionRefused) as ei4:
        check_contract("0.5", host_contract="0.4")
    if not ("0.5" in str(ei4.value) and "0.4" in str(ei4.value)):
        problems.append("a 0.4 host does not refuse 0.5 naming both")
    return problems


def test_CXC_PC_V05_T_VERSION_TABLE_0_5(tmp_path):
    cap = {"capabilities": ["agent-messaging"],
           "warnings": [{"id": "w", "title": "t", "text": "x"}]}
    rows = [
        # id, contract, ui, extra, installs, words the refusal must hold
        ("0.4-plain", "0.4", _ABSENT, {}, True, ()),
        ("0.4-ui", "0.4", A2, {}, False, ("ui", DEFINED_FROM_0_5)),
        ("0.4-embed", "0.4", _ABSENT, {"may_not_embed": True}, True, ()),
        ("0.5-plain", "0.5", _ABSENT, {}, True, ()),
        ("0.5-ui", "0.5", A2, {}, True, ()),
        ("0.5-all", "0.5", A2, dict(cap, may_not_embed=True), True, ()),
        ("0.3-ui", "0.3", A2, {}, False, ("ui", DEFINED_FROM_0_5)),
        ("0.2-ui", "0.2", A2, {}, False, ("ui", DEFINED_FROM_0_5)),
        ("0.1-ui", "0.1", A2, {}, False, ("ui", DEFINED_FROM_0_5)),
        ("0.3-embed", "0.3", _ABSENT, {"may_not_embed": True}, False,
         ("may_not_embed", "defined from contract 0.4")),
        ("0.2-caps", "0.2", _ABSENT, {"capabilities": ["agent-messaging"]}, False,
         ("capabilities", "defined from contract 0.3")),
        ("0.8-plain", "0.8", _ABSENT, {}, False, ("0.8", "0.7")),
    ]
    problems = [p for row in rows for p in _table_row_problems(tmp_path, row)]
    problems += _table_schema_problems() + _table_refusal_problems()
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V05-T-READS-0-4] and [CXC-PC-V05-MANIFEST-FROZEN-HOLDS]
# =========================================================================== #
#: field -> (requiredness, JSON type, defined from): the 21 fields of the 0.4 table
#: plus ui (22), as a literal ([CXC-PC-V05-MANIFEST-FROZEN-HOLDS])
FROZEN_0_5 = {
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
    "ui": ("optional", "object", "0.5"),
    "config_schema": ("required", "object", "0.1"),
}
#: the three keys inside ui and their requiredness
FROZEN_UI_KEYS = {"port_arg": "required", "ui_path": "required", "health_path": "optional"}


def _schema(c) -> dict:
    return json.loads(resources.files("compose_plugins.schema")
                      .joinpath(f"manifest-{c}.schema.json").read_text())


def _type_of(prop: dict) -> str:
    if "type" in prop:
        return prop["type"]
    vals = prop.get("enum") or [prop.get("const")]
    return {str: "string"}[type(vals[0])]


def _check_pinned(s5: dict, validator_core, validator_optional, validator_required) -> "list[str]":
    bad = []
    if set(s5["properties"]) != set(FROZEN_0_5) or set(validator_core) != set(FROZEN_0_5) | {"notices", "tab", "verbs"}:
        bad.append("field set differs")
    if set(s5["required"]) != {f for f, (r, _, _) in FROZEN_0_5.items() if r == "required"}:
        bad.append("required set differs")
    if set(validator_optional) != {f for f, (r, _, _) in FROZEN_0_5.items() if r == "optional"} | {"notices", "tab", "verbs"}:
        bad.append("validator optional set differs")
    for field, (_, typ, _) in FROZEN_0_5.items():
        if field in s5["properties"] and _type_of(s5["properties"][field]) != typ:
            bad.append(f"{field} retyped")
    uis = s5["properties"].get("ui", {})
    if set(uis.get("properties", {})) != set(FROZEN_UI_KEYS):
        bad.append("ui key set differs")
    if set(uis.get("required", ())) != {k for k, r in FROZEN_UI_KEYS.items() if r == "required"}:
        bad.append("ui required set differs")
    if uis.get("additionalProperties") is not False:
        bad.append("ui allows further keys")
    return bad


def test_CXC_PC_V05_MANIFEST_FROZEN_HOLDS_field_set_is_pinned():
    import compose_plugins.manifest as M
    assert len(FROZEN_0_5) == 22
    s5 = _schema("0.5")
    assert _check_pinned(s5, M.CORE_FIELDS, M.OPTIONAL_FIELDS, M.REQUIRED_FIELDS) == []
    assert tuple(M.UI_KEYS) == tuple(FROZEN_UI_KEYS) or set(M.UI_KEYS) == set(FROZEN_UI_KEYS)
    assert s5["additionalProperties"] is False
    # the shipped 0.5 schema equals the generated one
    assert (resources.files("compose_plugins.schema").joinpath("manifest-0.5.schema.json")
            .read_text() == M.render_schema_file("0.5"))
    # no required field was ever added after 0.1
    assert set(_schema("0.1")["required"]) == set(_schema("0.2")["required"]) == set(
        _schema("0.3")["required"]) == set(_schema("0.4")["required"]) == set(s5["required"])
    # negative control: a dropped, retyped or newly required field or ui key is caught
    broken = copy.deepcopy(s5)
    del broken["properties"]["standard_questions"]
    assert _check_pinned(broken, M.CORE_FIELDS, M.OPTIONAL_FIELDS, M.REQUIRED_FIELDS)
    broken = copy.deepcopy(s5)
    broken["required"].append("ui")
    assert _check_pinned(broken, M.CORE_FIELDS, M.OPTIONAL_FIELDS, M.REQUIRED_FIELDS)
    broken = copy.deepcopy(s5)
    broken["properties"]["ui"]["type"] = "string"
    assert _check_pinned(broken, M.CORE_FIELDS, M.OPTIONAL_FIELDS, M.REQUIRED_FIELDS)
    broken = copy.deepcopy(s5)
    broken["properties"]["ui"]["required"].append("health_path")
    assert _check_pinned(broken, M.CORE_FIELDS, M.OPTIONAL_FIELDS, M.REQUIRED_FIELDS)
    broken = copy.deepcopy(s5)
    del broken["properties"]["ui"]["properties"]["health_path"]
    assert _check_pinned(broken, M.CORE_FIELDS, M.OPTIONAL_FIELDS, M.REQUIRED_FIELDS)


def _frozen_file_problems() -> "list[str]":
    from compose_plugins.version import HOST_CONTRACT
    problems: "list[str]" = []
    # every fixture file and earlier schema file equals its digest at the 0.4 base
    for rel, want in BASE_DIGESTS.items():
        got = hashlib.sha256((LIB / rel).read_bytes()).hexdigest()
        if got != want:
            problems.append(f"{rel}: {got} != base {want}")
    # nothing was added to the fixture directories of the 0.4 suite
    on_disk = sorted(p.relative_to(LIB).as_posix() for p in (LIB / "fixtures").rglob("*")
                     if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    extra = [p for p in on_disk if p not in BASE_DIGESTS]
    if extra:
        problems.append(f"files added under fixtures/: {extra}")
    if HOST_CONTRACT != "0.7":
        problems.append(f"HOST_CONTRACT is {HOST_CONTRACT!r}")
    return problems


def _plain_manifest_problems(tmp_path) -> "list[str]":
    from wave2_helpers import fixture_copy
    problems: "list[str]" = []
    # a manifest of contract 0.1 to 0.4 reads on a 0.5 host as before: same
    # manifest_sha256 of the shipped bytes, no ui
    for contract in ("0.1", "0.2", "0.3", "0.4"):
        (tmp_path / contract).mkdir()
        src = fixture_copy(tmp_path / contract, "v1",
                           edit=lambda d, c=contract: d.update(contract=c), name="pkg")
        host, pm = make03(tmp_path / contract / "st")
        p = do_install(pm, src)
        if p.manifest.ui is not None:
            problems.append(f"{contract}: ui is not None")
        if p.manifest_sha256 != sha((src / "manifest.json").read_bytes()):
            problems.append(f"{contract}: manifest_sha256 changed")
        if contract in ("0.3", "0.4") and p.manifest.advisories != ():
            problems.append(f"{contract} plain manifest drew an advisory")
    return problems


def _path_and_ui_path_problems(tmp_path) -> "list[str]":
    from wave2_helpers import fixture_copy
    problems: "list[str]" = []
    # a 0.4 manifest whose config_schema has a property named `path` carries the
    # same advisory on a 0.5 host as under 0.4 (the 0.3 features apply to 0.3 and later)
    (tmp_path / "path").mkdir()
    src = fixture_copy(tmp_path / "path", "v1", name="pkg", edit=lambda d: (
        d.update(contract="0.4"), d["config_schema"]["properties"].update(path={"type": "string"})))
    host, pm = make03(tmp_path / "path" / "st")
    adv = pm.prepare_install(src).manifest.advisories
    if [(a.code, a.field) for a in adv] != [("config-grant-bearing",
                                              "config_schema/properties/path")]:
        problems.append(f"0.4 `path` advisory under a 0.5 host: {adv!r}")
    # a 0.4 manifest whose host section repeats ui_path with any value installs
    for n, val in enumerate(("/anything", 5)):
        d = tmp_path / f"rep{n}"
        d.mkdir()
        src = _fixture(d, "pkg", "0.4",
                       hosts_edit=lambda h, v=val: h.__setitem__("testhost", {"ui_path": v}))
        host, pm = make03(d / "st")
        ok, text, _ = _outcome(lambda: pm.prepare_install(src))
        if not ok:
            problems.append(f"a 0.4 manifest repeating ui_path={val!r} was refused: {text}")
    return problems


def _caps_problems(tmp_path) -> "list[str]":
    from wave2_helpers import fixture_copy
    problems: "list[str]" = []
    # the 0.3 and 0.4 features are valid under 0.5
    (tmp_path / "caps").mkdir()
    src = fixture_copy(tmp_path / "caps", "v1", name="pkg", edit=lambda d: d.update(
        contract="0.5", capabilities=["agent-messaging"], may_not_embed=True,
        warnings=[{"id": "w", "title": "t", "text": "x"}]))
    host, pm = make03(tmp_path / "caps" / "st")
    p = pm.prepare_install(src)
    if p.manifest.capabilities != ("agent-messaging",) or p.manifest.may_not_embed is not True:
        problems.append("0.5 manifest lost its capabilities or may_not_embed")
    return problems


def test_CXC_PC_V05_T_READS_0_4(tmp_path):
    problems = (_frozen_file_problems()
                + _plain_manifest_problems(tmp_path)
                + _path_and_ui_path_problems(tmp_path)
                + _caps_problems(tmp_path))
    assert not problems, "\n".join(problems)


# =========================================================================== #
# [CXC-PC-V05-T-UI-EXPOSURE]
# =========================================================================== #
UI_X = {"port_arg": "--port {port}", "ui_path": "/ui"}


def _exposure_host(root, exposure, gate=None, cls=None):
    """A stub host (the test host with a counting consent gate) whose ``ui_exposure``
    is set BEFORE the library is constructed with it; ``exposure`` None leaves the
    member undefined, so the base class supplies it."""
    from compose_plugins.lifecycle import PluginManager
    from wave2_helpers import MADE
    from v03_helpers import Host03
    host = (cls or Host03)(Path(root) / "state", "inprocess", gate=gate)
    if exposure is not None:
        host.ui_exposure = exposure
    pm = PluginManager(host)
    MADE.append(pm)
    return host, pm


def _x_rows():
    # id, v1 edits, v2 edits (contract 0.5), gate calls: (beyond-loopback, otherwise)
    return [
        ("X1", {"ui": UI_X}, {"ui": _with(UI_X, ui_path="/other")}, 1, 0),
        ("X2", {"ui": UI_X}, {"ui": _with(UI_X, port_arg="--p {port}")}, 1, 0),
        ("X3", {"ui": UI_X}, {"ui": _with(UI_X, health_path="/h")}, 1, 0),
        ("X4", {"ui": UI_X}, {}, 1, 0),
        ("X5", {}, {"ui": UI_X}, 1, 0),
        ("X6", {"ui": UI_X}, {"ui": _with(UI_X, port_arg=["--port", "{port}"])}, 0, 0),
        ("X7", {"ui": UI_X}, {"ui": UI_X}, 0, 0),
        ("X8", {"ui": UI_X}, dict(NET, ui=_with(UI_X, ui_path="/other")), 1, 1),
    ]


def test_CXC_PC_V05_T_UI_EXPOSURE(tmp_path):
    from compose_plugins.errors import ConsentDenied, PluginContractRefusal
    from compose_plugins.host import Host
    from compose_plugins.lifecycle import PluginManager
    from v03_helpers import Host03
    problems: "list[str]" = []
    for mode, beyond in (("beyond-loopback", True), ("loopback", False), (None, False)):
        for rid, first, second, want_b, want_o in _x_rows():
            tag = f"{mode}-{rid}"
            (tmp_path / tag).mkdir()
            host, pm = _exposure_host(tmp_path / tag, mode)
            p_install = do_install(pm, pkg(tmp_path / tag, "v1", contract="0.5", **first))
            if len(host.gate_calls) != 1:
                problems.append(f"{tag}: install called the gate {len(host.gate_calls)} times")
            install_text = p_install.content.text()
            if ("\nui: " in install_text) != beyond:
                problems.append(f"{tag}: the install consent content ui line is wrong")
            consent0 = len(consent_lines(pm))
            v2 = pkg(tmp_path / tag, "v2", contract="0.5", version_str="1.0.1", **second)
            prompt = pm.prepare_upgrade(v2)
            shown = prompt.content.text()
            n0 = len(host.gate_calls)
            pm.upgrade(v2, consented_sha256=prompt.manifest_sha256, operator="op",
                       accepted=True) if prompt.gate else do_upgrade(pm, v2)
            calls = len(host.gate_calls) - n0
            want = want_b if beyond else want_o
            if calls != want:
                problems.append(f"{tag}: gate called {calls} times, want {want}")
            # the consent content: a ui line only for a beyond-loopback host; granted unchanged
            ui_lines = [ln for ln in prompt.content.lines if ln.label == "ui"]
            if beyond:
                declared = second.get("ui")
                want_val = "none declared" if declared is None else None
                if len(ui_lines) != 1 or (want_val and ui_lines[0].value != want_val) or (
                        declared and json.dumps(declared["ui_path"]) not in ui_lines[0].value):
                    problems.append(f"{tag}: consent ui line {[l.value for l in ui_lines]}")
            elif ui_lines or "ui:" in shown:
                problems.append(f"{tag}: a loopback host's consent content has a ui line")
            ref = pm.prepare_upgrade(pkg(tmp_path / tag, "v2r", contract="0.5",
                                         version_str="1.0.1",
                                         **{k: v for k, v in second.items() if k != "ui"}))
            if tuple(prompt.content.granted) != tuple(ref.content.granted):
                problems.append(f"{tag}: ui changed the granted set")
            # no separate `ui` record key: the stored manifest is the one source, as authored
            rec = pm.record(D)
            if "ui" in rec:
                problems.append(f"{tag}: the installed record carries a ui key")
            if rec["manifest"].get("ui") != second.get("ui"):
                problems.append(f"{tag}: stored manifest ui {rec['manifest'].get('ui')!r} "
                                f"!= {second.get('ui')!r}")
            if len(consent_lines(pm)) != consent0 + (1 if want else 0):
                problems.append(f"{tag}: consent store lines {len(consent_lines(pm)) - consent0}")
    # a record written without the key reads as absent: a 0.4 install, then an upgrade
    (tmp_path / "rec04").mkdir()
    host, pm = _exposure_host(tmp_path / "rec04", "beyond-loopback")
    do_install(pm, pkg(tmp_path / "rec04", "v1", contract="0.4"))
    if "ui" in pm.record(D):
        problems.append("a 0.4 install wrote a ui key")
    n0 = len(host.gate_calls)
    do_upgrade(pm, pkg(tmp_path / "rec04", "v2", contract="0.5", version_str="1.0.1"))
    if len(host.gate_calls) - n0 != 0:
        problems.append("an absent ui read as a change when the new manifest has none")
    # X9: the spy refuses; v1 stays in place and a decline entry is written
    (tmp_path / "x9").mkdir()
    from compose_plugins.host import ConsentDecision
    host, pm = _exposure_host(tmp_path / "x9", "beyond-loopback",
                              gate=lambda r, CD: CD("refused" if r.kind == "upgrade"
                                                    else "granted", "gate"))
    do_install(pm, pkg(tmp_path / "x9", "v1", contract="0.5", ui=UI_X))
    log0 = len(log_lines(pm))
    v2 = pkg(tmp_path / "x9", "v2", contract="0.5", version_str="1.0.1",
             ui=_with(UI_X, ui_path="/other"))
    with pytest.raises(Exception):
        do_upgrade(pm, v2)
    if pm.record(D)["version"] != "1.0.0" or pm.record(D)["manifest"].get("ui") != UI_X:
        problems.append("X9: a refused ui upgrade did not leave v1 in place")
    if not any("decline" in str(e.get("event")) for e in log_lines(pm)[log0:]):
        problems.append(f"X9: no decline entry: {log_lines(pm)[log0:]}")
    # an unknown ui_exposure is refused at construction, naming the member and the value
    for n, bad in enumerate(("Loopback", "internet", "", None, 1, ["loopback"])):
        d = tmp_path / f"bad{n}"
        d.mkdir()
        host = Host03(d / "state", "inprocess")
        host.ui_exposure = bad
        files_before = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
        try:
            PluginManager(host)
            problems.append(f"ui_exposure={bad!r} was accepted by the library")
        except PluginContractRefusal as exc:
            if "ui_exposure" not in str(exc) or repr(bad) not in str(exc):
                problems.append(f"refusal for {bad!r} lacks the member or value: {exc}")
        if sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()) != files_before:
            problems.append(f"ui_exposure={bad!r}: a file was created or written")
        try:
            Host("testhost", state_root=tmp_path / f"hbad{n}", ui_exposure=bad)
            problems.append(f"Host(ui_exposure={bad!r}) was accepted")
        except PluginContractRefusal as exc:
            if "ui_exposure" not in str(exc):
                problems.append(f"Host refusal for {bad!r} does not name ui_exposure")
        if (tmp_path / f"hbad{n}").exists():
            problems.append(f"Host(ui_exposure={bad!r}) created its state root before refusing")
    assert Host("testhost", state_root=tmp_path / "dflt").ui_exposure == "loopback"
    assert not problems, "\n".join(problems)


_NODECL = object()


def _ctor_host(cls_exposure, kw):
    """A stub host class whose ui_exposure is declared at CLASS level (``cls_exposure``,
    None = not declared) and whose constructor is then called a second time with the
    Host keywords ``kw`` (None = no second call), as a real host's constructor would."""
    from compose_plugins.host import Host
    from v03_helpers import Host03

    class _H(Host03):
        def __init__(self, root, level="inprocess", gate=None):
            super().__init__(root, level, gate=gate)
            if kw is not None:
                Host.__init__(self, "testhost", state_root=root, minimum_isolation=level, **kw)
    if cls_exposure is not _NODECL:
        _H.ui_exposure = cls_exposure
    return _H


def test_CXC_PC_V05_T_UI_EXPOSURE_class_level_member(tmp_path):
    """[CXC-PC-V05-T-UI-EXPOSURE] X10 to X12 and the bad values, as class attribute and keyword."""
    from compose_plugins.errors import PluginContractRefusal
    from compose_plugins.lifecycle import PluginManager
    problems: "list[str]" = []

    def x1_calls(name, cls):
        (tmp_path / name).mkdir()
        host, pm = _exposure_host(tmp_path / name, None, cls=cls)
        p = do_install(pm, pkg(tmp_path / name, "v1", contract="0.5", ui=UI_X))
        n0 = len(host.gate_calls)
        do_upgrade(pm, pkg(tmp_path / name, "v2", contract="0.5", version_str="1.0.1",
                           ui=_with(UI_X, ui_path="/other")))
        return host.ui_exposure, any(ln.label == "ui" for ln in p.content.lines), \
            len(host.gate_calls) - n0
    # X10: class-level beyond-loopback, constructed with no keyword: gated once
    got = x1_calls("x10", _ctor_host("beyond-loopback", None))
    if got != ("beyond-loopback", True, 1):
        problems.append(f"X10 {got}")
    # X10b: the same through a constructor that calls Host.__init__ with no ui_exposure keyword
    got = x1_calls("x10b", _ctor_host("beyond-loopback", {}))
    if got != ("beyond-loopback", True, 1):
        problems.append(f"X10b {got}")
    # X11: the keyword "loopback" wins over the class-level value: zero gates
    got = x1_calls("x11", _ctor_host("beyond-loopback", {"ui_exposure": "loopback"}))
    if got != ("loopback", False, 0):
        problems.append(f"X11 {got}")
    # X12: other keywords only: the class-level value is kept
    got = x1_calls("x12", _ctor_host("beyond-loopback", {"isolation_levels": ["inprocess"]}))
    if got != ("beyond-loopback", True, 1):
        problems.append(f"X12 {got}")
    # a host with nothing declared is loopback
    got = x1_calls("none", _ctor_host(_NODECL, {}))
    if got != ("loopback", False, 0):
        problems.append(f"undefined {got}")
    # the six bad values: refused at attach as a class attribute, and as a keyword
    for n, bad in enumerate(("Loopback", "internet", "", None, 1, ["loopback"])):
        d = tmp_path / f"bad{n}"
        d.mkdir()
        host = _ctor_host(bad, None)(d / "state", "inprocess")
        files = sorted(q.relative_to(d).as_posix() for q in d.rglob("*") if q.is_file())
        try:
            PluginManager(host)
            problems.append(f"class-level {bad!r} was accepted at attach")
        except PluginContractRefusal as exc:
            if "ui_exposure" not in str(exc) or repr(bad) not in str(exc):
                problems.append(f"class-level {bad!r}: refusal lacks member or value: {exc}")
        if files != sorted(q.relative_to(d).as_posix() for q in d.rglob("*") if q.is_file()):
            problems.append(f"class-level {bad!r}: a file was created or written")
        # keyword form: refused when the host is constructed (earlier than attach) or at attach
        k = tmp_path / f"kw{n}"
        k.mkdir()
        try:
            h = _ctor_host(_NODECL, {"ui_exposure": bad})(k / "state", "inprocess")
            PluginManager(h)
            problems.append(f"keyword {bad!r} was accepted")
        except PluginContractRefusal as exc:
            if "ui_exposure" not in str(exc):
                problems.append(f"keyword {bad!r}: refusal does not name ui_exposure")
    assert not problems, "\n".join(problems)


def test_CXC_PC_V05_T_UI_EXPOSURE_record_has_no_ui_key(tmp_path):
    """[CXC-PC-V05-UI-EXPOSURE] rule (6): the old ui is read from the stored manifest; a
    hand-edited record `ui` key changes no gate count."""
    (tmp_path / "h").mkdir()
    host, pm = _exposure_host(tmp_path / "h", "beyond-loopback")
    do_install(pm, pkg(tmp_path / "h", "v1", contract="0.5", ui=UI_X))
    rec = pm.record(D)
    assert "ui" not in rec
    pm.installs.put(D, dict(rec, ui={"port_arg": "--zzz {port}", "ui_path": "/zzz"}))
    n0 = len(host.gate_calls)
    do_upgrade(pm, pkg(tmp_path / "h", "v2", contract="0.5", version_str="1.0.1", ui=UI_X))
    assert len(host.gate_calls) - n0 == 0
    n0 = len(host.gate_calls)
    do_upgrade(pm, pkg(tmp_path / "h", "v3", contract="0.5", version_str="1.0.2",
                       ui=_with(UI_X, ui_path="/changed")))
    assert len(host.gate_calls) - n0 == 1


# =========================================================================== #
# [CXC-PC-V05-T-EXPOSURE-WIDENING]
# =========================================================================== #
def test_CXC_PC_V05_T_EXPOSURE_WIDENING(tmp_path):
    from compose_plugins.consent import ConsentRecord
    from compose_plugins.errors import ConsentRefused
    from compose_plugins.lifecycle import PluginManager, ui_exposure_findings
    from wave2_helpers import MADE
    from v03_helpers import Host03
    problems: "list[str]" = []
    root = tmp_path / "state"

    def attach(exposure, gate=None):
        h = Host03(root, "inprocess", gate=gate)
        if exposure is not None:
            h.ui_exposure = exposure
        pm = PluginManager(h)
        MADE.append(pm)
        return h, pm

    def tree():
        return {q.relative_to(root).as_posix(): q.read_bytes()
                for q in sorted(root.rglob("*")) if q.is_file()}

    def call(h):
        before = tree()
        out = ui_exposure_findings(h)
        if tree() != before:
            problems.append("ui_exposure_findings changed the state root")
        return out
    h1, pm1 = attach("loopback")
    # W1: install P (ui) and Q (no ui) on a loopback host
    do_install(pm1, pkg(tmp_path, "p1", contract="0.5", ui=UI_X))
    q_src = tmp_path / "q1"
    from wave2_helpers import fixture_copy

    def q_edit(d):
        d["contract"] = "0.5"
        d["domain"] = "quiet"
        d.pop("bus", None)
    q = fixture_copy(tmp_path, "v1", edit=q_edit, name="q1")
    do_install(pm1, q)
    if call(h1) != ():
        problems.append("W1: not empty")
    # W2: a beyond-loopback host over the same state root
    h2, pm2 = attach("beyond-loopback")
    f = call(h2)
    if [(x.domain, x.version, x.ui) for x in f] != [(D, "1.0.0", UI_X)]:
        problems.append(f"W2: {f}")
    # W3: upgrade P, nothing but the version changed: gated once, the line carries the key
    n0 = len(h2.gate_calls)
    do_upgrade(pm2, pkg(tmp_path, "p2", contract="0.5", version_str="1.0.1", ui=UI_X))
    if len(h2.gate_calls) - n0 != 1:
        problems.append("W3: gate not called once")
    if consent_lines(pm2)[-1].get("ui_exposure") != "beyond-loopback":
        problems.append("W3: consent line lacks the key")
    if call(h2) != ():
        problems.append("W3: finding not cleared")
    # W4: a further upgrade asks nothing
    n0 = len(h2.gate_calls)
    do_upgrade(pm2, pkg(tmp_path, "p3", contract="0.5", version_str="1.0.2", ui=UI_X))
    if len(h2.gate_calls) - n0 != 0:
        problems.append("W4: gated again")
    # W5: a fresh loopback-installed plug-in, beyond host, refused upgrade: stays in
    root2_before = root
    root = tmp_path / "state5"
    h5a, pm5a = attach("loopback")
    do_install(pm5a, pkg(tmp_path / "w5", "p1", contract="0.5", ui=UI_X)) if (
        tmp_path / "w5").mkdir() is None else None
    h5, pm5 = attach("beyond-loopback", gate=lambda r, CD: CD("refused", "gate"))
    if len(call(h5)) != 1:
        problems.append("W5: not in findings")
    try:
        do_upgrade(pm5, pkg(tmp_path / "w5", "p2", contract="0.5", version_str="1.0.1", ui=UI_X))
        problems.append("W5: a refusing gate upgraded")
    except Exception:
        pass
    if len(call(h5)) != 1:
        problems.append("W5: a refusal cleared the finding")
    if "ui_exposure" in consent_lines(pm5)[-1]:
        problems.append("W5: the refusal line carries the key")
    # W6: install R (ui) on the beyond-loopback host: key at install, never a finding
    root = tmp_path / "state6"
    h6, pm6 = attach("beyond-loopback")
    do_install(pm6, pkg(tmp_path / "w6", "p1", contract="0.5", ui=UI_X)) if (
        tmp_path / "w6").mkdir() is None else None
    if consent_lines(pm6)[-1].get("ui_exposure") != "beyond-loopback" or call(h6) != ():
        problems.append("W6: key missing or R found")
    # no ui: the line has no key even on a beyond-loopback host
    root = tmp_path / "state6b"
    h6b, pm6b = attach("beyond-loopback")
    do_install(pm6b, fixture_copy(tmp_path, "v1", edit=lambda d: d.update(contract="0.5"),
                                  name="noui"))
    if "ui_exposure" in consent_lines(pm6b)[-1]:
        problems.append("a plug-in without ui got the key")
    # W7: the loopback host over the W3 root sees nothing
    root = root2_before
    h7, _ = attach("loopback")
    if call(h7) != ():
        problems.append("W7: not empty")
    # the reader accepts only the exact value, naming the key
    base = consent_lines(pm2)[-1]
    try:
        ConsentRecord.from_json(dict(base, ui_exposure="yes"))
        problems.append("the reader accepted another value")
    except ConsentRefused as exc:
        if "ui_exposure" not in str(exc):
            problems.append("reader refusal does not name the key")
    assert not problems, "\n".join(problems)


def test_CXC_PC_V05_T_EXPOSURE_WIDENING_web_index_shows_findings(tmp_path):
    from compose_plugins.lifecycle import PluginManager
    from compose_plugins.web import PluginManagerApp
    from wave2_helpers import MADE
    from v03_helpers import Host03
    root = tmp_path / "state"
    h1 = Host03(root, "inprocess")
    pm1 = PluginManager(h1)
    MADE.append(pm1)
    do_install(pm1, pkg(tmp_path, "p1", contract="0.5", ui=UI_X))
    h2 = Host03(root, "inprocess")
    h2.ui_exposure = "beyond-loopback"
    h2.auth_hook = lambda env: env.get("_ident")
    pm2 = PluginManager(h2)
    MADE.append(pm2)
    app = PluginManagerApp(pm2)
    st, hd, page = wsgi(app, "", "/")
    assert st.startswith("200") and "ui-exposure-findings" in page and D in page
    h1.auth_hook = lambda env: env.get("_ident")
    app1 = PluginManagerApp(pm1)
    st, hd, page1 = wsgi(app1, "", "/")
    assert "ui-exposure-findings" not in page1


def test_CXC_PC_V05_T_EXPOSURE_WIDENING_reader_refuses_null_ui_exposure(tmp_path):
    """[CXC-PC-V05-EXPOSURE-WIDENING] rule (5): the reader accepts the key only with the exact
    string; null and any other value are refused naming the key (as for eula_sha256)."""
    from compose_plugins.consent import ConsentRecord
    from compose_plugins.errors import ConsentRefused
    from v03_helpers import Host03
    from compose_plugins.lifecycle import PluginManager
    from wave2_helpers import MADE
    host = Host03(tmp_path / "state", "inprocess")
    host.ui_exposure = "beyond-loopback"
    pm = PluginManager(host)
    MADE.append(pm)
    do_install(pm, pkg(tmp_path, "v1", contract="0.5", ui=UI_X))
    line = consent_lines(pm)[-1]
    assert ConsentRecord.from_json(line).ui_exposure == "beyond-loopback"      # control
    for bad in (None, "", "loopback", "Beyond-Loopback", True, 1, ["beyond-loopback"]):
        with pytest.raises(ConsentRefused) as ei:
            ConsentRecord.from_json(dict(line, ui_exposure=bad))
        assert "ui_exposure" in str(ei.value), (bad, str(ei.value))
    # and through the store: a line holding null makes the store unreadable, naming the key
    with open(Path(host.state_root) / "consent.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(line, ui_exposure=None), sort_keys=True) + "\n")
    with pytest.raises(ConsentRefused) as ei:
        pm.consent.records()
    assert "ui_exposure" in str(ei.value)
