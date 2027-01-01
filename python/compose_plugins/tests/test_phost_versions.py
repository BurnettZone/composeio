"""Old and new together: contract 0.6, the manifests of older contracts, and a plug-in that
compose-plugins 0.5.3 installed (PHOST-R-VERSIONS). The state of that plug-in is in
data/state-0.5.3, made by the released 0.5.3; HOW-MADE.txt there says how."""
from __future__ import annotations

import json
import shutil
from importlib import resources
from pathlib import Path

import pytest

from compose_plugins.consent import render_consent
from compose_plugins.errors import ManifestRefused
from compose_plugins.manifest import NO_PACKAGE, schema_for, validate_manifest
from compose_plugins.version import HOST_CONTRACT

from conftest import empty_section
from phost_helpers import LONG, desk, manifest, within  # noqa: F401 - desk is a fixture
from wave2_helpers import wait_for

STATE = Path(__file__).resolve().parent / "data" / "state-0.5.3"
OLD = ["0.1", "0.2", "0.3", "0.4", "0.5"]
DOMAIN = "label_printer"


def check(data: dict):
    return validate_manifest(data, host="testhost", section_validator=empty_section,
                             package=NO_PACKAGE)


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #
def test_old_contract_the_host_has_0_6_with_its_own_schema_file():
    # (0.7) the host is 0.7 now (request and reply); 0.6 keeps its own file, read as before
    assert HOST_CONTRACT == "0.7"
    raw = resources.files("compose_plugins.schema").joinpath("manifest-0.6.schema.json")
    assert json.loads(raw.read_text(encoding="utf-8")) == schema_for({"contract": "0.6"})
    assert schema_for({"contract": "0.6"})["x-compose-plugins-contract"] == "0.6"
    assert schema_for({"contract": "0.5"})["x-compose-plugins-contract"] == "0.5"
    assert "notices" not in schema_for({"contract": "0.5"})["properties"]


@pytest.mark.parametrize("notices", [{"publishes": ["mail"]}, {}, {"publishes": ["Mail"]}],
                         ids=repr)
@pytest.mark.parametrize("contract", OLD)
def test_old_contract(contract, notices):
    with pytest.raises(ManifestRefused) as ei:
        check(manifest(notices=notices, contract=contract))
    assert set(ei.value.fields) == {"notices"}
    assert "0.6" in ei.value.refusals[0].message


@pytest.mark.parametrize("contract", OLD)
def test_old_contract_without_notices_is_read_as_before(contract):
    """Green before the build too: it stays, to show that old manifests don't change."""
    m = check(manifest(contract=contract))
    shown = render_consent(m, host="testhost", runs_as="subprocess",
                           render_host_section=lambda section: [])
    assert "notices" not in [line.label for line in shown.lines]
    assert list(shown.granted) == sorted(
        [f"bus.publish:plugins/printer/{n}:EVENT" for n in ("done", "pong")]
        + [f"bus.subscribe:plugins/printer/{n}:EVENT" for n in ("do", "job")])


# --------------------------------------------------------------------------- #
# An installed plug-in of 0.5.3
# --------------------------------------------------------------------------- #
@pytest.fixture
def old_host(tmp_path, desk):  # noqa: F811
    """Today's host over a copy of the state that 0.5.3 wrote."""
    state = tmp_path / "state-of-0.5.3"
    shutil.copytree(STATE, state, ignore=shutil.ignore_patterns("HOW-MADE.txt", "__pycache__"))
    for name in ("installs.json", "installs.jsonl", "consent.jsonl"):
        path = state / name
        path.write_text(path.read_text().replace("@STATE@", str(state)))
    return desk(state=state)


def prints(d, jobs: int) -> None:
    """The plug-in does its work: two copies of each label, by its stored config."""
    got, bus = [], d.host.bus()
    bus.on_message(lambda m: got.append(m.data) if m.namespace.endswith("/printed") else None)
    within(LONG, bus.publish_event, f"plugins/{DOMAIN}/job", "job", {"n": jobs}, "test")
    assert wait_for(lambda: got == [{"labels": 2 * jobs}], LONG), got


def newer(tmp_path, contract: str) -> Path:
    """Version 1.0.1 of the same plug-in, which asks for nothing more."""
    src = tmp_path / "label_printer-1.0.1"
    shutil.copytree(STATE / "installed" / DOMAIN, src,
                    ignore=shutil.ignore_patterns("__pycache__"))
    data = json.loads((src / "manifest.json").read_text())
    data.update(version="1.0.1", contract=contract)
    (src / "manifest.json").write_text(json.dumps(data, indent=2) + "\n")
    return src


@pytest.mark.parametrize("contract", ["0.5", "0.6"])
def test_old_plugin(old_host, tmp_path, contract):
    """With contract 0.5 it is green before the build too: it stays, to show that a plug-in
    of today runs on, and is updated, without a question."""
    d, consent = old_host, old_host.state / "consent.jsonl"
    before = consent.read_bytes()
    assert before and d.pm.state(DOMAIN) == "enabled"
    assert d.pm.resume(DOMAIN) == "running", d.pm.status(DOMAIN)
    prints(d, 3)
    prompt = d.update(newer(tmp_path, contract))
    assert not prompt.gate
    assert d.pm.record(DOMAIN)["version"] == "1.0.1" and d.pm.status(DOMAIN) == "running"
    prints(d, 4)
    d.pm.disable(DOMAIN, operator="op")
    d.pm.enable(DOMAIN, operator="op")
    assert d.host.asked == [], "the gate ran"
    assert consent.read_bytes() == before, "consent.jsonl changed"
