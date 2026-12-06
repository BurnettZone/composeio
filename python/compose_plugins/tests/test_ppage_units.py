"""A plug-in's page in the host: the tab, the data folder and the address at home (contract
0.6)."""
from __future__ import annotations

import json
import logging

import pytest

from compose_plugins.consent import granted_set, render_consent
from compose_plugins.errors import ConsentDenied, ManifestRefused, PluginContractRefusal
from compose_plugins.host import Host
from compose_plugins.manifest import NO_PACKAGE, schema_for, validate_manifest

from conftest import empty_section
from phost_helpers import desk, manifest, package, read_lines  # noqa: F401 - a fixture

UI = {"port_arg": "--port {port}", "ui_path": "/"}
WHY = "to answer from the sofa"
HOME_HOST = ".".join(("192", "168", "1", "20"))  # built in parts: a private address, never written whole
HOME = {"host": HOME_HOST, "token": "tok-5f1c9a77"}
MAIL = {"publishes": ["mail", "dsd"]}

#: what the plug-in of phost_helpers does at its start here: write down what it was told
TOLD = """    def start(self, bus):
        import os, subprocess, sys
        told = {k: getattr(self, k, "missing") for k in ("data_dir", "ui_home", "ui_port")}
        words = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(os.getpid())],
                               capture_output=True, text=True).stdout
        with open(self.config.out + ".told", "a") as fh:
            fh.write(json.dumps([told, words + repr(sys.argv), dict(os.environ)]) + "\\n")
"""


def page(notices=None, contract="0.6", version="1.0.0", **keys) -> dict:
    data = manifest(notices=notices, contract=contract, version=version)
    data.update(keys)
    return data


def check(data: dict):
    return validate_manifest(data, host="testhost", section_validator=empty_section,
                             package=NO_PACKAGE)


def refused(data: dict) -> list:
    with pytest.raises(ManifestRefused) as ei:
        check(data)
    return ei.value.refusals


def lines(data: dict, level="subprocess") -> dict:
    shown = render_consent(check(data), host="testhost", runs_as=level,
                           render_host_section=lambda section: [])
    assert [g for g in shown.granted if g.startswith("ui.")] == \
        sorted(ln.grant for ln in shown.lines if (ln.grant or "").startswith("ui."))
    ours = [ln for ln in shown.lines if (ln.grant or "").startswith("ui.")]
    assert {ln.label for ln in ours} <= {"page"}
    return {ln.grant: ln.value for ln in ours}


def source(d, data: dict, body: str = ""):
    src = package(d.root, data)
    path = src / "printer" / "plugin.py"
    old = "    def start(self, bus):\n"
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, TOLD + body))
    return src


def told(d) -> list:
    """What each start was told so far, and its command line and environment as one text."""
    return [(x[0], x[1] + json.dumps(x[2]))
            for x in read_lines(d.root / "printer.out.told")]


# --------------------------------------------------------------------------- #
# The tab
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tab, line", [
    ({"after": "decisions", "badge": "dsd"}, 'shows a tab below "decisions", with a number'),
    ({"after": "decisions"}, 'shows a tab below "decisions"'),
    ({"badge": "dsd"}, "shows a tab with a number"), ({}, "shows a tab")])
def test_tab_has_one_line_in_the_consent(tab, line):
    assert lines(page(MAIL, ui=UI, tab=tab)) == {"ui.tab": line}


@pytest.mark.parametrize("tab, field", [
    (None, "tab"), ([], "tab"), ("decisions", "tab"), ({"before": "x"}, "tab.before"),
    ({"after": "Decisions"}, "tab.after"), ({"after": None}, "tab.after"),
    ({"after": ""}, "tab.after"), ({"after": "a" * 33}, "tab.after"),
    ({"after": "a\n"}, "tab.after"), ({"after": ["a"]}, "tab.after"),
    ({"badge": "disk"}, "tab.badge"), ({"badge": "Mail"}, "tab.badge"),
    ({"badge": 1}, "tab.badge")], ids=repr)
def test_tab_names_only_the_wrong_field(tab, field):
    assert [r.field for r in refused(page(MAIL, ui=UI, tab=tab))] == [field]


def test_tab_needs_the_page_and_the_kind():
    assert [r.field for r in refused(page(MAIL, tab={"badge": "mail"}))] == ["tab"]
    assert [r.field for r in refused(page(ui=UI, tab={"badge": "mail"}))] == ["tab.badge"]
    got = [r.field for r in refused(page({"publishes": 5}, ui=UI, tab={"badge": "mail"}))]
    assert got == ["notices.publishes"]
    check(page(ui=UI, tab={"after": "a" * 32}))


def test_tab_for_the_host(desk):  # noqa: F811
    d = desk()
    with pytest.raises(PluginContractRefusal):
        d.pm.tab("printer")
    d.install(source(d, page(MAIL, ui=UI)))
    assert d.pm.tab("printer") is None
    for n, tab in enumerate(({"after": "decisions", "badge": "dsd"}, {"after": "b"},
                             {"badge": "mail"}, {}), start=1):
        d.update(source(d, page(MAIL, ui=UI, tab=tab, version=f"1.{n}.0")))
        assert d.pm.tab("printer") == {"after": tab.get("after"), "badge": tab.get("badge")}
    assert d.host.asked == ["printer"] * 2, "a tab is asked for once"
    d.host.decision = "refused"
    with pytest.raises(ConsentDenied):
        d.update(source(d, page(dict(publishes=["disk"]), ui=UI, tab={"badge": "disk"},
                                version="2.0.0")))
    assert d.pm.tab("printer") == {"after": None, "badge": None}
    d.pm.uninstall("printer", operator="op")
    with pytest.raises(PluginContractRefusal):
        d.pm.tab("printer")


# --------------------------------------------------------------------------- #
# The data folder
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_data_dir_is_told_and_stays(desk, level):  # noqa: F811
    d = desk(level=level)
    d.install(source(d, page()))
    d.enable()
    d.pm.disable("printer", operator="op")
    d.pm.enable("printer", operator="op")
    d.update(source(d, page(version="1.1.0")))
    d.again()
    assert d.pm.resume("printer") == "running"
    want = d.host.data_dir("printer")
    assert want.is_absolute() and not want.exists(), "the library made the folder"
    assert [x["data_dir"] for x, _ in told(d)] == [str(want)] * 4
    assert [x["ui_home"] for x, _ in told(d)] == ["missing"] * 4    # it has no home_network


def test_data_dir_of_a_host_with_a_relative_folder_is_a_full_path(desk, monkeypatch):  # noqa: F811
    d = desk(level="inprocess")          # no child: it may find the library by a relative path
    monkeypatch.chdir(d.root)
    d.host.data_dir = lambda domain: f"mine/{domain}"
    d.install(source(d, page()))
    d.enable()
    assert told(d)[0][0]["data_dir"] == str(d.root / "mine" / "printer")


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_data_dir_does_not_stop_a_plugin_with_a_fixed_one(desk, level):  # noqa: F811
    d = desk(level=level)
    src = source(d, page())
    path = src / "printer" / "plugin.py"
    path.write_text(path.read_text() + "\n    data_dir = property(lambda self: 'its own')\n")
    d.install(src)
    d.enable()
    assert told(d)[0][0]["data_dir"] == "its own"


# --------------------------------------------------------------------------- #
# The address at home
# --------------------------------------------------------------------------- #
AT_HOME = dict(UI, home_network=WHY)


def at_home(d, answers, **kw):
    """The plug-in of a host that gives ``answers`` one after the other."""
    todo = list(answers)

    def ui_home(domain):
        assert domain == "printer"
        answer = todo.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    d.host.ui_home = ui_home
    d.install(source(d, page(ui=AT_HOME), **kw))
    return todo


def test_ui_home_is_told_anew_at_each_start_and_only_over_the_link(desk, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    second = dict(HOME, token="tok-other-1234")
    d = desk()
    todo = at_home(d, [HOME, second, None])
    d.enable()
    d.pm.disable("printer", operator="op")
    d.pm.enable("printer", operator="op")
    d.update(source(d, page(ui=AT_HOME, version="1.1.0")))
    assert d.pm.status("printer") == "running" and not todo
    got = told(d)
    assert [x["ui_home"] for x, _ in got] == [HOME, second, None]
    assert all(type(x["ui_port"]) is int for x, _ in got)
    shown = "".join(seen for _, seen in got) + caplog.text + repr(d.host.statuses)
    assert "--port" in shown, "the search doesn't see the command line"
    stored = "".join(p.read_text() for p in d.state.glob("*.json*"))
    for home in (HOME, second):
        assert home["token"] not in shown + stored


def test_ui_home_stays_out_of_a_status_that_repeats_it(desk):  # noqa: F811
    d = desk()
    at_home(d, [HOME, HOME], body="        raise RuntimeError(f'no {self.ui_home}')\n")
    d.pm.configure("printer", {"out": str(d.root / "printer.out")}, operator="op")
    status = d.pm.enable("printer", operator="op")
    assert status.startswith("failed(") and "<token>" in status
    assert HOME["token"] not in status + repr(d.host.statuses)


def test_ui_home_stays_out_of_the_log_of_a_refused_name(desk, caplog):  # noqa: F811
    d = desk()
    at_home(d, [HOME], body="        bus.on_message(lambda m: None)\n")
    d.enable()
    run = d.pm.running("printer")
    run._refuse(f"notice/{HOME['token']}/mail", "STATE")
    assert "<token>" in caplog.text and HOME["token"] not in caplog.text


def test_ui_home_a_raise_counts_as_none_and_is_logged(desk, caplog):  # noqa: F811
    d = desk()
    at_home(d, [RuntimeError(f"broke with {HOME['token']}")])
    d.enable()
    assert told(d)[0][0]["ui_home"] is None
    assert "ui_home raised RuntimeError" in caplog.text and HOME["token"] not in caplog.text


@pytest.mark.parametrize("wrong", [
    HOME_HOST, {}, {"host": HOME_HOST}, {"token": "t"}, dict(HOME, port=1),
    dict(HOME, host="printer.local"), dict(HOME, host="::1"), dict(HOME, host=3232235796),
    dict(HOME, host=HOME_HOST + ":80"), dict(HOME, host=None), dict(HOME, token=""),
    dict(HOME, host="0.0.0.0"),
    dict(HOME, token=5), (HOME_HOST, "t")], ids=repr)
def test_ui_home_another_value_refuses_the_start(desk, wrong):  # noqa: F811
    d = desk()
    at_home(d, [wrong, wrong])
    d.pm.configure("printer", {"out": str(d.root / "printer.out")}, operator="op")
    before = d.pm.record("printer")
    with pytest.raises(PluginContractRefusal) as ei:
        d.pm.enable("printer", operator="op")
    assert "ui_home" in str(ei.value) and HOME["token"] not in str(ei.value)
    assert d.pm.record("printer") == before and d.pm.running("printer") is None


def test_ui_home_a_wrong_value_refuses_an_update_before_it_changes_anything(desk):  # noqa: F811
    d = desk()
    at_home(d, [HOME, "wrong"])
    d.enable()
    before, pid = d.pm.record("printer"), d.pm.running("printer").pid
    with pytest.raises(PluginContractRefusal):
        d.update(source(d, page(ui=AT_HOME, version="1.1.0")))
    assert d.pm.record("printer") == before and d.pm.running("printer").pid == pid


@pytest.mark.parametrize("how", ["default", "no method"])
def test_ui_home_of_a_host_written_before_it_is_none(desk, monkeypatch, how):  # noqa: F811
    d = desk()
    if how == "no method":
        monkeypatch.delattr(Host, "ui_home")
    d.install(source(d, page(ui=AT_HOME)))
    d.enable()
    assert told(d)[0][0]["ui_home"] is None


def test_ui_home_is_not_asked_without_the_key_or_inside_the_host(desk):  # noqa: F811
    d = desk()
    d.host.ui_home = lambda domain: pytest.fail("asked")
    d.install(source(d, page(ui=UI)))
    d.enable()
    assert told(d)[0][0]["ui_home"] == "missing"         # not given: it has no home_network


def test_ui_home_inside_the_host_is_none(desk):  # noqa: F811
    d = desk(level="inprocess")
    d.host.ui_home = lambda domain: HOME
    d.install(source(d, page(ui=AT_HOME)))
    d.enable()
    assert told(d)[0][0]["ui_home"] is None and told(d)[0][0]["ui_port"] is None


def test_home_consent(desk):  # noqa: F811
    line = f"can be opened from other devices in your home network: {WHY}"
    assert lines(page(ui=AT_HOME)) == {"ui.home_network": line}
    d = desk()
    d.install(source(d, page(ui=UI)))
    d.update(source(d, page(ui=AT_HOME, version="1.1.0")))
    assert d.host.asked == ["printer"] * 2, "it passed without the gate"
    assert [ln.value for ln in d.host.gate_calls[1].content.lines if ln.added] == [line]
    prompt = d.update(source(d, page(ui=UI, version="1.2.0")))
    assert not prompt.gate


@pytest.mark.parametrize("why", ["", " ", "x" * 121, "two\nlines", "two\u2028lines", 5, None,
                                 [WHY]], ids=repr)
def test_home_network_is_one_line_of_120_characters(why):
    assert [r.field for r in refused(page(ui=dict(UI, home_network=why)))] == ["ui.home_network"]
    check(page(ui=dict(UI, home_network="x" * 120)))


def test_the_screen_and_the_granted_set_say_the_same():
    """They are two walks over the manifest; the record of the consent is compared with both."""
    m = check(page(dict(MAIL, subscribes=["notice/operator/*"]), ui=AT_HOME, tab={}))
    shown = render_consent(m, host="testhost", runs_as="subprocess",
                           render_host_section=lambda section: [])
    granted = granted_set(m, host="testhost", render_host_section=lambda section: [])
    assert granted == list(shown.granted)
    assert {"notice.publish:mail", "notice.publish:dsd", "notice.subscribe:notice/operator/*",
            "ui.tab", "ui.home_network"} <= set(granted)


# --------------------------------------------------------------------------- #
# Old and new
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("contract", ["0.1", "0.2", "0.3", "0.4", "0.5"])
def test_page_contract(contract):
    for keys, field in (({"ui": UI, "tab": {}}, "tab"), ({"ui": AT_HOME}, "ui.home_network")):
        named = {r.field: r.message for r in refused(page(contract=contract, **keys))}
        assert "0.6" in named.pop(field)
        assert set(named) == (set() if contract == "0.5" else {"ui"})
    if contract == "0.5":
        assert lines(page(contract=contract, ui=UI)) == {}


def test_page_in_the_schema_file():
    jsonschema = pytest.importorskip("jsonschema")

    def errors(data):
        return list(jsonschema.Draft202012Validator(schema_for(data)).iter_errors(data))
    good = page(MAIL, ui=AT_HOME, tab={"after": "decisions", "badge": "dsd"})
    assert not errors(good) and check(good)
    assert errors(page(MAIL, tab={})), "a tab without ui"
    assert errors(dict(good, tab={"after": "Decisions"}))
    assert errors(dict(good, ui=dict(UI, home_network="x" * 121)))
    assert errors(page(contract="0.5", ui=AT_HOME))
    assert not errors(page(contract="0.5", ui=UI))
