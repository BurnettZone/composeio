"""The key ``notices`` in the manifest, and the one owner of each kind (PHOST-MANIFEST,
PHOST-R-MANIFEST, PHOST-R-OWNER)."""
from __future__ import annotations

import json
import threading

import pytest

from compose_plugins.derive import build
from compose_plugins.errors import ManifestRefused, PluginContractRefusal
from compose_plugins.manifest import NO_PACKAGE, schema_for, validate_manifest

from conftest import empty_section
from phost_helpers import LONG, desk, manifest, within  # noqa: F401 - desk is a fixture

LISTS = ["publishes", "subscribes"]
GOOD = {"publishes": ["mail", "dsd"], "subscribes": ["notice/operator/mail", "notice/agent-a/*"]}


def check(data: dict):
    return validate_manifest(data, host="testhost", section_validator=empty_section,
                             package=NO_PACKAGE)


def refusal(data: dict):
    """The one refusal of a manifest with one mistake."""
    with pytest.raises(ManifestRefused) as ei:
        check(data)
    print(ei.value)
    assert len(ei.value.refusals) == 1, ei.value.fields
    return ei.value.refusals[0]


# --------------------------------------------------------------------------- #
# PHOST-R-MANIFEST
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("notices", [
    {}, {"publishes": []}, {"subscribes": []}, {"publishes": [], "subscribes": []},
    {"publishes": ["mail"], "subscribes": ["notice/operator/*"]}, GOOD,
    {"publishes": ["k" * 32, "d", "a_b-1"]},
    {"publishes": [f"k{n}" for n in range(16)]},
    {"subscribes": [f"notice/agent-{n}/mail" for n in range(16)]},
    {"subscribes": ["notice/*", "notice/*/mail", "notice/operator/*", "notice/operator/mail"]},
    {"subscribes": ["notice/nobody/mail", f"notice/{'A' * 64}/*", "notice/0_a-B/mail"]},
], ids=lambda n: json.dumps(n)[:40])
def test_entries_that_pass(notices):
    data = manifest(notices=notices)
    assert check(data).data["notices"] == notices


#: what is wrong, and the kind that the right form shows
WRONG = [("Mail", "mail"), ("*", "mail"), ("watch/mail", "mail"), ("notice/a/b/mail", "mail"),
         ("notice/agent-a/Mail", "mail"), ("", "mail"), ("mail\n", "mail"), ("1mail", "mail"),
         ("k" * 33, "mail"), ("notice/*/*", "mail"), ("notice/", "mail"),
         ("notice/agent a/mail", "mail")]


@pytest.mark.parametrize("entry, kind", WRONG + [
    ("notice/agent-a/mail", "mail"), ("notice/agent-a/dsd", "dsd"), ("DSD", "dsd"),
    ("notice/*/mail", "mail"), ("notice/operator/*", "mail"), ("notice/*", "mail")])
def test_entries_of_publishes_that_are_refused(entry, kind):
    got = refusal(manifest(notices={"publishes": ["disk", entry]}))
    assert str(got) == f'notices.publishes[1]: {entry!r} is not a kind; write "{kind}"'


@pytest.mark.parametrize("entry", [entry for entry, _ in WRONG] + [
    "mail", "notice/mail", "notice/-a/mail", f"notice/{'a' * 65}/mail",
    "notice/operator/mail\n"])
def test_entries_of_subscribes_that_are_refused(entry):
    got = refusal(manifest(notices={"subscribes": ["notice/*/disk", entry]}))
    assert got.field == "notices.subscribes[1]"
    assert repr(entry) in got.message
    assert got.message.endswith('; write "notice/operator/mail"')


@pytest.mark.parametrize("key", LISTS)
@pytest.mark.parametrize("many", [False, True], ids=["double", "17th"])
def test_entries_a_double_and_a_17th_are_only_named(key, many):
    form = "{}" if key == "publishes" else "notice/operator/{}"
    kinds = [f"k{n}" for n in range(17)] if many else ["mail", "dsd", "mail"]
    entries = [form.format(kind) for kind in kinds]
    got = refusal(manifest(notices={key: entries}))
    assert got.field == f"notices.{key}[{len(entries) - 1}]"
    assert repr(entries[-1]) in got.message
    assert "write " not in got.message


@pytest.mark.parametrize("notices", [
    None, [], "mail", ["mail"], {"publishes": "mail"}, {"publishes": None},
    {"subscribes": {"notice/*": True}}, {"publish": ["mail"]}, {"publishes": [], "accepts": []},
    {"publishes": [5]}, {"publishes": [["mail"]]}, {"subscribes": [None]},
    {"subscribes": [{"namespace": "notice/operator/mail", "type": "STATE"}]}], ids=repr)
def test_entries_anything_else_is_refused(notices):
    data = manifest()
    data["notices"] = notices
    with pytest.raises(ManifestRefused) as ei:
        check(data)
    assert ei.value.fields and all(f.startswith("notices") for f in ei.value.fields)


def test_entries_in_the_schema_file():
    jsonschema = pytest.importorskip("jsonschema")
    shipped = schema_for({"contract": "0.6"})
    assert shipped["x-compose-plugins-contract"] == "0.6"
    reader = jsonschema.Draft202012Validator(shipped)
    assert list(reader.iter_errors(manifest(notices=GOOD))) == []
    for key, entry in (("publishes", "Mail"), ("publishes", "notice/agent-a/mail"),
                       ("subscribes", "mail"), ("subscribes", "notice/a/b/mail")):
        assert list(reader.iter_errors(manifest(notices={key: [entry]}))), (key, entry)


@pytest.mark.parametrize("key", LISTS)
def test_notice_in_bus(key):
    data = manifest(notices=GOOD)
    data["bus"][key].append({"namespace": "notice/agent-a/mail", "type": "STATE"})
    got = refusal(data)
    assert got.field.startswith(f"bus.{key}[2]")
    assert "notices" in got.message


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_build_keeps_notices(desk, level):  # noqa: F811
    d = desk(level=level)
    src = d.source(notices=GOOD)
    built = src / "manifest.json"
    before = built.read_bytes()
    build(src)
    assert json.loads(built.read_bytes())["notices"] == GOOD
    assert json.loads(built.read_bytes()) == json.loads(before)
    d.install(src)
    d.enable()                                   # the drift check runs here


# --------------------------------------------------------------------------- #
# PHOST-R-OWNER
# --------------------------------------------------------------------------- #
def refused_unasked(d, step, src, why: str) -> None:
    """``step`` with ``src`` is refused for ``why``, before anyone is asked."""
    asked, domains = list(d.host.asked), {x: d.pm.record(x) for x in d.pm.installs.domains()}
    with pytest.raises(PluginContractRefusal) as ei:
        step(src)
    assert why in str(ei.value)
    assert d.host.asked == asked
    assert {x: d.pm.record(x) for x in d.pm.installs.domains()} == domains


def sends(d, domain, *kinds, version="1.0.0"):
    return d.source(domain, version, {"publishes": list(kinds)} if kinds else None)


TAKEN = 'notices.publishes[{}]: "{}" belongs to {}'


@pytest.mark.parametrize("kind", ["watch", "disk"])
def test_owner_the_host(desk, kind):  # noqa: F811
    d = desk(host_kinds=["disk", "ctx"])
    refused_unasked(d, d.install, sends(d, "printer", "mail", kind),
                    TAKEN.format(1, kind, "the host"))
    d.install(sends(d, "printer", "mail"))
    refused_unasked(d, d.update, sends(d, "printer", kind, "mail", version="1.1.0"),
                    TAKEN.format(0, kind, "the host"))


@pytest.mark.parametrize("how", ["installed", "disabled", "disabled-restarted"])
def test_owner_another_plugin(desk, how):  # noqa: F811
    d = desk()
    d.install(sends(d, "printer", "mail"))
    if how != "installed":
        d.enable()
        d.pm.disable("printer", operator="op")
    if how == "disabled-restarted":
        d.again()
    why = TAKEN.format(0, "mail", "the plug-in printer")
    refused_unasked(d, d.install, sends(d, "scanner", "mail"), why)
    d.install(sends(d, "scanner", "dsd"))
    refused_unasked(d, d.update, sends(d, "scanner", "mail", "dsd", version="1.1.0"), why)


def test_owner_its_own_kind_does_not_stop_an_update(desk):  # noqa: F811
    d = desk()
    d.install(sends(d, "printer", "mail"))
    d.update(sends(d, "printer", "mail", version="1.1.0"))
    assert d.pm.record("printer")["version"] == "1.1.0"


def test_owner_a_kind_is_free_after_an_uninstall_or_an_update_without_it(desk):  # noqa: F811
    d = desk()
    d.install(sends(d, "printer", "mail", "dsd"))
    d.update(sends(d, "printer", "mail", version="1.1.0"))
    d.install(sends(d, "scanner", "dsd"))
    d.pm.uninstall("printer", operator="op")
    d.update(sends(d, "scanner", "dsd", "mail", version="1.1.0"))
    assert d.pm.record("scanner")["version"] == "1.1.0"


def test_owner_reading_a_kind_takes_nothing(desk):  # noqa: F811
    d = desk(host_kinds=["disk"])
    everything = {"subscribes": ["notice/*", "notice/*/disk", "notice/*/watch", "notice/*/mail"]}
    d.install(d.source("printer", notices=everything))
    d.install(d.source("scanner", notices={"publishes": ["mail"], **everything}))


def test_owner_a_plugin_keeps_a_kind_that_the_host_claims_later(desk):  # noqa: F811
    d = desk()
    d.install(sends(d, "printer", "mail"))
    d.again(host_kinds=["mail"])
    d.update(sends(d, "printer", "mail", version="1.1.0"))
    assert d.pm.record("printer")["version"] == "1.1.0"


@pytest.mark.parametrize("outcome", ["refused", "raises", "granted"])
@pytest.mark.parametrize("step", ["update", "install"])
def test_two_at_once(desk, step, outcome):  # noqa: F811
    d = desk()
    if step == "update":
        d.install(sends(d, "printer"))
        d.install(sends(d, "scanner"))
    run = getattr(d, step)
    first, second = (sends(d, x, "mail", version="1.1.0") for x in ("printer", "scanner"))
    # what the operator is shown for the second was made before the first began
    ready = getattr(d.pm, "prepare_upgrade" if step == "update" else "prepare_install")(second)
    go = getattr(d.pm, "upgrade" if step == "update" else "install")

    def second_goes_on():
        return go(second, consented_sha256=ready.manifest_sha256, operator="op", accepted=True)
    d.host.gate_calls.clear()
    d.host.hold["printer"], box = threading.Event(), {}

    def first_runs():
        try:
            run(first)
        except Exception as exc:                 # noqa: BLE001 - looked at below
            box["error"] = exc
    thread = threading.Thread(target=first_runs, daemon=True)
    thread.start()
    assert d.host.waits.wait(LONG), box
    with pytest.raises(PluginContractRefusal) as ei:
        within(LONG, second_goes_on)
    assert TAKEN.format(0, "mail", "the plug-in printer") in str(ei.value)
    assert d.host.asked == ["printer"], "the second was asked"
    d.host.decision = outcome
    d.host.hold["printer"].set()
    thread.join(LONG)
    assert not thread.is_alive() and ("error" in box) == (outcome != "granted")
    d.host.decision = "granted"
    if outcome == "granted":
        refused_unasked(d, run, second, TAKEN.format(0, "mail", "the plug-in printer"))
    else:
        run(second)
        assert d.host.asked == ["printer", "scanner"]
        assert d.pm.record("scanner")["version"] == "1.1.0"
