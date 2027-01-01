"""Request and reply, layer 1 ([SPEC:REQREP-REQUEST-REPLY]): the manifest key ``verbs``, its consent
lines, one owner for each verb, and the plug-ins of the contracts before 0.7, which run as before.
"""
from __future__ import annotations

import json
import threading

import pytest

from compose_plugins.consent import render_consent
from compose_plugins.derive import build, manifest_bytes_from
from compose_plugins.errors import ConsentDenied, ManifestRefused, OperatorDeclined
from compose_plugins.lifecycle import PluginManager
from compose_plugins.manifest import NO_PACKAGE, Manifest, schema, validate_manifest
from compose_plugins.requests import RequestHost
from compose_plugins.version import HOST_CONTRACT
from conftest import valid_manifest
from phost_helpers import GateHost
from reqrep_helpers import LONG, VERB, Desk, TOwner, manifest, package
from wave2_helpers import TestHost, wait_for


def _validate(verbs=None, contract="0.7"):
    m = valid_manifest()
    m["contract"] = contract
    if verbs is not None:
        m["verbs"] = verbs
    return validate_manifest(m, host="composeio", section_validator=lambda s: [],
                             package=NO_PACKAGE)


def _refusals(verbs, contract="0.7") -> "list[tuple[str, str]]":
    with pytest.raises(ManifestRefused) as exc:
        _validate(verbs, contract)
    return [(r.field, r.message) for r in exc.value.refusals]


@pytest.fixture
def desk(tmp_path):
    made: list = []

    def make(**kw) -> Desk:
        made.append(Desk(tmp_path / f"desk-{len(made)}", **kw))
        return made[-1]
    try:
        yield make
    finally:
        for one in made:
            one.close()


# --------------------------------------------------------------------------- #
# CFG-REQREP-VERB-MANIFEST
# --------------------------------------------------------------------------- #
def check_verbs_entries() -> None:
    assert _refusals({"answers": ["Operator Questions"]}) == [
        ("verbs.answers[0]", "'Operator Questions' is not a verb; write \"operator_questions\"")]
    assert _refusals({"answers": ["Operator"]})[0][1].endswith('write "operator"')
    assert _refusals({"asks": ["a.b.c"]})[0][0] == "verbs.asks[0]"
    assert _refusals({"watches": ["x" * 33]})[0][0] == "verbs.watches[0]"
    assert _refusals({"asks": ["one", "one"]}) == [("verbs.asks[1]", "stands in the list twice")]
    many = [f"v{n}" for n in range(17)]
    assert _refusals({"watches": many}) == [
        ("verbs.watches[16]", "is one too many: at most 16 entries are allowed")]
    assert [f for f, _ in _refusals({"settings": {"dedupe": "none"}})] == ["verbs.settings"]
    assert [f for f, _ in _refusals(["answers"])] == ["verbs"]
    ok = _validate({"answers": ["operator_questions"], "asks": ["decision_file"],
                    "watches": ["factlattice-write"]})
    assert ok.verbs("answers") == ["operator_questions"]
    assert ok.verbs("watches") == ["factlattice-write"]
    for bad in (["Bad"], ["a.b.c"], ["x" * 33], "decision_file"):
        with pytest.raises(ValueError) as exc:
            RequestHost(None, name="main", host_verbs=bad)
        assert "host_verbs" in str(exc.value)


def test_verbs_entries(tmp_path):
    """TEST-REQREP-VERBS-ENTRIES."""
    check_verbs_entries()
    with pytest.raises(ValueError) as exc:
        PluginManager(TestHost(tmp_path / "s"), host_verbs=["Operator"])
    assert "'Operator'" in str(exc.value)


def test_scen_malformed_verbs_entry():
    """SCEN-REQREP-MALFORMED-VERBS-ENTRY."""
    check_verbs_entries()


def test_verbs_schema_of_contract_0_7():
    """HOST_CONTRACT is 0.7 with its own schema file, which carries ``verbs``; 0.6 does not."""
    assert HOST_CONTRACT == "0.7"
    assert "verbs" in schema("0.7")["properties"] and "verbs" not in schema("0.6")["properties"]
    assert schema("0.7")["properties"]["verbs"]["properties"]["answers"]["maxItems"] == 16


# --------------------------------------------------------------------------- #
# CFG-REQREP-CONSENT-LINES
# --------------------------------------------------------------------------- #
def _lines(m: Manifest, runs_as="subprocess", previous=None):
    content = render_consent(m, host="composeio", runs_as=runs_as, render_host_section=lambda s: [],
                             previous_granted=previous, previous_runs_as=runs_as if previous
                             else None)
    return [(ln.value, ln.grant, ln.added) for ln in content.lines if ln.label == "verbs"], content


def test_verbs_consent_lines(desk):
    """TEST-REQREP-VERBS-CONSENT-LINES."""
    m = _validate({"answers": ["operator_questions"], "asks": ["decision_file"],
                   "watches": ["decision_file"]})
    lines, content = _lines(m)
    assert lines == [
        ('answers "operator_questions" requests from other plug-ins and from agents, and acts on '
         "them", "verb.answer:operator_questions", False),
        ('asks for "decision_file", which the plug-in that answers it acts on',
         "verb.ask:decision_file", False),
        ('reads the requests for "decision_file", which other plug-ins and agents send, and does '
         "not answer them", "verb.watch:decision_file", False)]
    assert {"verb.answer:operator_questions", "verb.ask:decision_file",
            "verb.watch:decision_file"} <= set(content.granted)
    inproc, _ = _lines(m, "inprocess")
    assert all(v.endswith(" (it runs inside the host, which can't hold it to this)")
               for v, _, _ in inproc)
    assert _lines(_validate(None))[0] == []
    widened, content = _lines(_validate({"answers": ["operator_questions"],
                                         "asks": ["decision_file", "other"]}),
                              previous=list(content.granted))
    assert [(g, a) for _, g, a in widened] == [("verb.answer:operator_questions", False),
                                               ("verb.ask:decision_file", False),
                                               ("verb.ask:other", True)]
    assert content.widens
    d = desk()
    d.install(d.source("asker", {"asks": [VERB, "other"]}))
    narrowed = d.update(d.source("asker", {"asks": [VERB]}, version="1.0.1"))
    assert narrowed.gate is False
    added = d.update(d.source("asker", {"asks": [VERB], "watches": ["other"]}, version="1.0.2"))
    assert added.gate is True
    assert [ln.added for ln in added.content.lines if ln.grant == "verb.watch:other"] == [True]


# --------------------------------------------------------------------------- #
# REQ-REQREP-VERB-OWNERSHIP
# --------------------------------------------------------------------------- #
def test_old_contract_verbs():
    """TEST-REQREP-OLD-CONTRACT-VERBS: a 0.6 manifest with ``verbs`` is refused naming the key
    and 0.7; one without passes."""
    ((field, message),) = _refusals({"asks": [VERB]}, contract="0.6")
    assert field == "verbs" and "0.7" in message
    assert _validate(None, contract="0.6").contract == "0.6"


def test_build_keeps_verbs(tmp_path):
    """TEST-REQREP-OLD-CONTRACT-VERBS ``test_build_keeps_verbs``: a build keeps the key."""
    data = manifest("keeper", {"answers": [VERB], "asks": ["other"]})
    core = {k: v for k, v in data.items() if k not in ("config_schema", "bus")}
    kept = json.loads(manifest_bytes_from(core, {"type": "object"}, None))
    assert kept["verbs"] == data["verbs"]
    src = package(tmp_path, data)
    built = json.loads(build(src).read_text())
    assert built["verbs"] == {"answers": [VERB], "asks": ["other"]}


def check_verb_owner(d: Desk) -> None:
    d.add("alpha", {"answers": [VERB]}, mode="answer", enable=False)

    def refused(domain, verbs, version="1.0.0") -> "list[tuple[str, str]]":
        with pytest.raises(ManifestRefused) as exc:
            d.pm.prepare_install(d.source(domain, verbs, version=version))
        return [(r.field, r.message) for r in exc.value.refusals]
    asked_before = len(d.host.gate_calls)
    assert refused("beta", {"answers": ["hostverb"]}) == [
        ("verbs.answers[0]", '"hostverb" belongs to the host')]
    assert refused("beta", {"answers": ["free", VERB]}) == [
        ("verbs.answers[1]", f'"{VERB}" belongs to the plug-in alpha')]
    d.pm.configure("alpha", {"out": str(d.root / "alpha.out"), "mode": "answer",
                             "verb": VERB}, operator="op")
    assert d.pm.enable("alpha", operator="op") == "running"
    d.pm.disable("alpha", operator="op")
    assert refused("beta", {"answers": [VERB]})[0][1].endswith("the plug-in alpha")
    assert len(d.host.gate_calls) == asked_before               # refused before anyone is asked
    assert d.pm.enable("alpha", operator="op") == "running"      # an update needs it enabled
    d.update(d.source("alpha", {"answers": [VERB], "asks": ["x"]}, version="1.0.1"))
    with pytest.raises(ValueError) as exc:
        d.pm.register_owner(TOwner(VERB))
    assert "the plug-in alpha" in str(exc.value)
    d.pm.uninstall("alpha", operator="op")
    d.install(d.source("beta", {"answers": [VERB]}))
    assert d.pm.state("beta") == "installed"


def test_verb_owner(desk):
    """TEST-REQREP-VERB-OWNER."""
    check_verb_owner(desk(host_verbs=["hostverb"]))


def test_scen_verb_already_owned(desk):
    """SCEN-REQREP-VERB-ALREADY-OWNED."""
    check_verb_owner(desk(host_verbs=["hostverb"]))


def check_two_at_once(tmp_path) -> None:
    host = GateHost(tmp_path / "state", "subprocess")
    d = Desk(tmp_path, host=host)
    try:
        d.install(d.source("one", {"asks": ["x"]}))
        d.install(d.source("two", {"asks": ["x"]}))
        hold = host.hold["one"] = threading.Event()
        host.waits.clear()
        failure = []

        def first():
            try:
                d.update(d.source("one", {"answers": [VERB]}, version="1.0.1"))
            except (ConsentDenied, OperatorDeclined) as exc:
                failure.append(exc)
        t = threading.Thread(target=first)
        t.start()
        assert host.waits.wait(LONG)
        with pytest.raises(ManifestRefused) as exc:
            d.pm.prepare_upgrade(d.source("two", {"answers": [VERB]}, version="1.0.1"))
        assert "belongs to the plug-in one" in str(exc.value)
        assert host.asked.count("two") == 1                       # only its install
        host.decision = "refused"
        hold.set()
        t.join(LONG)
        assert failure
        host.decision = "granted"
        del host.hold["one"]
        d.update(d.source("two", {"answers": [VERB]}, version="1.0.1"))
        assert Manifest(d.pm.record("two")["manifest"]).verbs("answers") == [VERB]
    finally:
        for event in host.hold.values():
            event.set()
        d.close()


def test_two_at_once_verb(tmp_path):
    """TEST-REQREP-TWO-AT-ONCE-VERB."""
    check_two_at_once(tmp_path)


def test_scen_two_updates_one_verb(tmp_path):
    """SCEN-REQREP-TWO-UPDATES-ONE-VERB."""
    check_two_at_once(tmp_path)


# --------------------------------------------------------------------------- #
# Plug-ins of contracts 0.1 to 0.6 run unchanged
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["subprocess", "inprocess"])
def test_plugins_of_contracts_0_1_to_0_6_run_unchanged(desk, level):
    """A plug-in of each earlier contract installs, starts and talks on the bus as before:
    no reply namespace, no ``request_link``, nothing in its configure line, no verbs line in its
    consent, and nothing under verbs/ or replies/."""
    d = desk(level=level)
    for minor in range(1, 7):
        domain = f"old{minor}"
        src = d.source(domain, None, contract=f"0.{minor}")
        prompt = d.pm.prepare_install(src)
        assert not [ln for ln in prompt.content.lines if ln.label == "verbs"]
        assert not [g for g in prompt.content.granted if g.startswith("verb.")]
        d.pm.install(src, consented_sha256=prompt.manifest_sha256, operator="op", accepted=True)
        out = d.root / f"{domain}.out"
        d.pm.configure(domain, {"out": str(out)}, operator="op")
        assert d.pm.enable(domain, operator="op") == "running"
        assert wait_for(lambda: d.lines(domain, "start"), LONG)
        assert d.lines(domain, "start") == [["start", None]]
        run = d.pm.running(domain)
        assert getattr(run, "reply_to", None) is None
        d.do(domain)
    assert not d.collector.seen
    assert set(d.pm.counts().values()) == {0}
