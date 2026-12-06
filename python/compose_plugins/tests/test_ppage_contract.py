"""Old and new together: ``tab`` and ``home_network`` belong to contract 0.6, and a plug-in
without them is shown, and updated, as before (PPAGE-R-VERSIONS)."""
from __future__ import annotations

import pytest

from compose_plugins.errors import ManifestRefused

from ppage_helpers import (  # noqa: F401 - desk is a fixture
    DOMAIN, HOME_UI, UI, HostOfToday, check, content, desk, manifest,
)

NEW_KEYS = {"tab": ({"ui": UI, "tab": {"after": "decisions"}}, "tab", "tab"),
            "empty tab": ({"ui": UI, "tab": {}}, "tab", "tab"),
            "wrong tab": ({"ui": UI, "tab": {"after": "Decisions"}}, "tab", "tab"),
            "home": ({"ui": HOME_UI}, "ui.home_network", "home_network")}


@pytest.mark.parametrize("case", NEW_KEYS)
def test_page_contract(case):
    keys, field, name = NEW_KEYS[case]
    with pytest.raises(ManifestRefused) as ei:
        check(manifest(contract="0.5", **keys))
    assert set(ei.value.fields) == {field}
    assert name in str(ei.value.refusals[0]) and "0.6" in ei.value.refusals[0].message


@pytest.mark.parametrize("contract", ["0.1", "0.2", "0.3", "0.4"])
def test_page_contract_a_tab_in_a_still_older_one(contract):
    """Such a manifest can't have `ui` either, so only `tab` is looked at."""
    with pytest.raises(ManifestRefused) as ei:
        check(manifest(contract=contract, tab={}))
    assert "tab" in ei.value.fields
    assert [r for r in ei.value.refusals if r.field == "tab" and "0.6" in r.message]


# --------------------------------------------------------------------------- #
# A manifest without the two keys
# --------------------------------------------------------------------------- #
ABSENT = "(absent \u2014 not declared in the manifest)"
#: the whole consent of today for the manifest of the tests: label and words
TODAY = [
    ("name", "Page printer"), ("version", "1.0.0"), ("description", "A plug-in for the tests."),
    ("code owners", ABSENT), ("documentation", f"https://example.invalid/{DOMAIN}"),
    ("run form", "python"), ("runs as", "subprocess"), ("code this installs", "(none)"),
    ("publishes", f"{ABSENT} \u2014 no bus needed"),
    ("subscribes", f"{ABSENT} \u2014 no bus needed"), ("testhost permissions", "(none)")]


def ui_line(keys: dict, exposure: str) -> list:
    """The line that a host with pages beyond its own machine shows since contract 0.5."""
    if exposure == "loopback":
        return []
    return [("ui", 'port_arg: "--port {port}"; ui_path: "/"; health_path: none declared'
             if "ui" in keys else "none declared")]


@pytest.mark.parametrize("exposure", ["loopback", "beyond-loopback"])
@pytest.mark.parametrize("contract, keys", [
    ("0.1", {}), ("0.4", {}), ("0.5", {}), ("0.5", {"ui": UI}), ("0.6", {"ui": UI})],
    ids=["0.1", "0.4", "0.5", "0.5-ui", "0.6-ui"])
def test_page_contract_without_the_keys_no_new_line(contract, keys, exposure):
    """For the older contracts it is green before the build too: it stays, to show that the
    consent of a plug-in of today doesn't change."""
    shown = content(manifest(contract=contract, **keys), ui_exposure=exposure)
    assert [(x.label, x.value) for x in shown.lines] == TODAY + ui_line(keys, exposure)
    assert shown.granted == ()


class OpenHost(HostOfToday):
    __test__ = False
    ui_exposure = "beyond-loopback"


@pytest.mark.parametrize("host", [HostOfToday, OpenHost])
@pytest.mark.parametrize("contract", ["0.5", "0.6"])
def test_page_contract_without_the_keys_no_new_question(desk, contract, host):  # noqa: F811
    """With contract 0.5 it is green before the build too: it stays, for a plug-in of today."""
    d = desk(host=host)
    d.install(d.source(contract="0.5", ui=UI))
    d.enable()
    d.again()
    assert d.pm.resume(DOMAIN) == "running"
    assert d.host.gate_calls == []
    prompt = d.update(d.source(version="1.0.1", contract=contract, ui=UI))
    assert not prompt.gate and d.host.gate_calls == []
    assert d.pm.record(DOMAIN)["version"] == "1.0.1" and d.pm.status(DOMAIN) == "running"
