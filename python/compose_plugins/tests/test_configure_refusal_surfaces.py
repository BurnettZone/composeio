"""What a refused configure looks like from outside ([CXC-PC-LIFECYCLE-CONFIG]
configure-rule): the web manager's answer, the install log, a plug-in that is
installed but not running, one that has drifted, and a value that is not JSON."""
from __future__ import annotations

import atexit
import datetime
import os
import sys
from pathlib import Path

import pytest

from compose_plugins import ConfigRefused
from compose_plugins.derive import DriftRefused
from compose_plugins.errors import PluginContractRefusal
from compose_plugins.web import PluginManagerApp
from wave2_helpers import fixture_copy, install, make, wait_for
from test_wave2_web import call

D = "hello_world"


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_web_configure_answers_409_naming_the_field_and_stores_nothing(tmp_path, level):
    host, pm = make(tmp_path, level, auth=lambda env: env.get("_ident"))
    install(pm, fixture_copy(tmp_path, "v1"))
    log = pm.install_log.path.read_bytes()
    status, _, body = call(PluginManagerApp(pm), "", f"/plugin/{D}/configure",
                           method="POST", form={"config": '{"greeting": 42}'})
    assert status.split()[0] == "409", status
    assert "config:greeting:" in body
    assert not pm.configs.exists(D)
    assert pm.install_log.path.read_bytes() == log


def test_configure_of_a_stopped_inprocess_plugin_leaves_the_host_modules_as_they_were(tmp_path):
    host, pm = make(tmp_path, "inprocess")
    install(pm, fixture_copy(tmp_path, "v1"))
    before = (list(sys.path), set(n for n in sys.modules if n.split(".")[0] == D))
    pm.configure(D, {"greeting": "hi"})
    with pytest.raises(ConfigRefused) as ei:
        pm.configure(D, {"greeting": 42})
    assert ei.value.reasons and isinstance(ei.value, ValueError)
    assert (list(sys.path), set(n for n in sys.modules if n.split(".")[0] == D)) == before
    assert pm.configs.get(D) == {"greeting": "hi"}


def test_configure_of_a_drifted_running_inprocess_plugin_is_refused(tmp_path):
    host, pm = make(tmp_path, "inprocess")
    install(pm, fixture_copy(tmp_path, "v1"))
    pm.enable(D)
    assert wait_for(lambda: pm.status(D) == "running")
    rec = pm.record(D)
    rec["manifest"]["config_schema"]["properties"]["greeting"]["default"] = "changed"
    pm.installs.put(D, rec)
    log = pm.install_log.path.read_bytes()
    with pytest.raises(DriftRefused):
        pm.configure(D, {"greeting": "valid"})
    assert not pm.configs.exists(D)
    assert pm.install_log.path.read_bytes() == log
    assert pm.status(D) == "running"


MARK = "CONFIGURE_FIXTURE_IMPORTED"
AT_IMPORT = f"""
import atexit, os
atexit.register(lambda: None)
os.environ[{MARK!r}] = "1"
"""


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
@pytest.mark.parametrize("exits", [False, True], ids=["returns", "raises-SystemExit"])
def test_configure_of_a_stopped_plugin_runs_none_of_its_code_in_the_host(
        tmp_path, monkeypatch, level, exits):
    monkeypatch.setenv(MARK, "")          # so that teardown removes whatever a leak set
    monkeypatch.delenv(MARK)
    host, pm = make(tmp_path, level)
    install(pm, fixture_copy(tmp_path, "v1"))
    plugin = Path(pm.record(D)["path"]) / D / "plugin.py"
    plugin.write_text(AT_IMPORT + ("raise SystemExit(3)\n" if exits else "") + plugin.read_text())
    log = pm.install_log.path.read_bytes()
    hooks, modules = atexit._ncallbacks(), set(sys.modules)
    if exits:
        with pytest.raises(PluginContractRefusal):
            pm.configure(D, {"greeting": "hi"})
        assert not pm.configs.exists(D)
        assert pm.install_log.path.read_bytes() == log
    else:
        pm.configure(D, {"greeting": "hi"})
        assert pm.configs.get(D) == {"greeting": "hi"}
    assert os.environ.get(MARK) is None     # not ``in os.environ``: a failure prints it all
    assert atexit._ncallbacks() == hooks
    assert not [n for n in set(sys.modules) - modules if n.split(".")[0] == D]


def _circular():
    value = {"greeting": "x"}
    value["again"] = [value]
    return value


@pytest.mark.parametrize("value, reason", [
    ({"items": [{}, {"when": datetime.datetime(2026, 1, 1)}]},
     "config:items.1.when: not JSON (datetime)"),
    ({"greeting": "x", "tags": ("a", {1})}, "config:tags.1: not JSON (set)"),
    ({"items": {(1, 2): 3}}, "config:items: not JSON (tuple key)"),
    (_circular(), "config:again.0: not JSON (circular reference)"),
    (object(), "config:<root>: not JSON (object)"),
    ({"greeting": 10 ** 5000}, "config:greeting: not JSON (integer too large)"),
    ({"items": [1, -(10 ** 5000)]}, "config:items.1: not JSON (integer too large)"),
    ({"items": {10 ** 5000: 1}}, "config:items: not JSON (integer too large)"),
], ids=["datetime", "set", "tuple-key", "circular", "root", "huge-int", "huge-int-nested",
        "huge-int-key"])
def test_a_value_that_is_not_json_is_named_by_the_path_of_the_first_such_item(
        tmp_path, value, reason):
    host, pm = make(tmp_path, "inprocess")
    install(pm, fixture_copy(tmp_path, "v1"))
    log = pm.install_log.path.read_bytes()
    with pytest.raises(ConfigRefused) as ei:
        pm.configure(D, value)
    assert ei.value.reasons == [reason]
    assert not pm.configs.exists(D)
    assert pm.install_log.path.read_bytes() == log


def _change_the_consented_default(pm):
    rec = pm.record(D)
    rec["manifest"]["config_schema"]["properties"]["greeting"]["default"] = "changed"
    pm.installs.put(D, rec)


@pytest.mark.parametrize("level, running", [("inprocess", False), ("inprocess", True),
                                            ("subprocess", False), ("subprocess", True)])
def test_a_drift_refusal_names_the_operation_that_was_refused(tmp_path, level, running):
    host, pm = make(tmp_path, level)
    install(pm, fixture_copy(tmp_path, "v1"))
    if running:
        pm.enable(D)
        assert wait_for(lambda: pm.status(D) == "running")
    _change_the_consented_default(pm)
    with pytest.raises(DriftRefused) as ei:
        pm.configure(D, {"greeting": "valid"})
    assert str(ei.value).startswith(f"configure REFUSED for '{D}': class/manifest drift"), \
        str(ei.value)
    if not running:
        with pytest.raises(DriftRefused) as ei:
            pm.enable(D)
        assert str(ei.value).startswith(f"enable REFUSED for '{D}': class/manifest drift")


@pytest.mark.parametrize("level", ["inprocess", "subprocess"])
def test_an_import_that_fails_is_reported_as_that_and_not_as_drift(tmp_path, level):
    host, pm = make(tmp_path, level)
    install(pm, fixture_copy(tmp_path, "v1"))
    plugin = Path(pm.record(D)["path"]) / D / "plugin.py"
    plugin.write_text("import a_module_that_is_not_there\n" + plugin.read_text())
    for op, call_it in (("configure", lambda: pm.configure(D, {"greeting": "hi"})),
                        ("enable", lambda: pm.enable(D))):
        with pytest.raises(DriftRefused) as ei:
            call_it()
        text = str(ei.value)
        assert text.startswith(f"{op} REFUSED for '{D}': run.entry "), text
        assert "does not resolve: ModuleNotFoundError: No module named " \
               "'a_module_that_is_not_there'" in text, text
        assert "drift" not in text
        assert [p for p, _, _ in ei.value.diffs] == ["run.entry"]
    assert not pm.configs.exists(D)
