"""configure() must validate before it stores.

A running plug-in is given an edit that its own config schema refuses. The
host must refuse the edit, naming the field, leave the stored config exactly
as it was (byte for byte), and leave the plug-in running and restartable on
that stored config. Today ``PluginManager.configure`` stores whatever it is
given and only the next start parks, so the refusal cases below are RED on
purpose: this file asserts the wanted behaviour and does not fix the host.

Public API only: ``PluginManager.configure/enable/disable/status``, and the
stored file read as bytes from the host's state root.
"""
from __future__ import annotations

import json
import textwrap

import pytest

from wave2_helpers import fixture_copy, install, make, pongs, wait_for

D = "hello_world"
LEVELS = ["inprocess", "subprocess"]

PLUGIN_WITH_MODELS = textwrap.dedent('''
    """hello-world with a list of models in its config."""
    from typing import ClassVar

    from pydantic import BaseModel

    from composebus.plugin import ComposePlugin

    GREETING = "plugins/hello_world/greeting"
    PING = "plugins/hello_world/ping"
    PONG = "plugins/hello_world/pong"


    class Item(BaseModel):
        name: str
        size: int = 1


    class HelloWorld(ComposePlugin):
        class Config(BaseModel):
            greeting: str = "hello"
            items: list[Item] = []

        name = "hello_world"
        version = "1.0.0"
        publishes = [GREETING, PONG]
        subscribes = [PING]
        bus_types: ClassVar[dict] = {GREETING: "STATE", PONG: "EVENT", PING: "EVENT"}

        def start(self, bus):
            self._bus = bus
            self._n = 0
            self._running = True
            bus.publish_state(GREETING, self.config.greeting, source="plugin:hello_world")
            bus.subscribe_events(PING, self._on_ping)

        def _on_ping(self, namespace, event_type, data):
            if not getattr(self, "_running", False):
                return
            self._n += 1
            self._bus.publish_event(PONG, "pong",
                                    {"greeting": self.config.greeting, "n": self._n},
                                    source="plugin:hello_world")

        def stop(self):
            self._running = False
            self._bus = None
''')


def _models_package(tmp_path):
    """hello-world whose Config also holds ``items``: a list of models."""
    import sys
    import types
    mod = types.ModuleType("_items_plugin_schema")
    sys.modules[mod.__name__] = mod
    try:
        exec(compile(PLUGIN_WITH_MODELS, "<items-plugin>", "exec"), mod.__dict__)
        schema = mod.HelloWorld.Config.model_json_schema()
    finally:
        sys.modules.pop(mod.__name__, None)

    def edit(d):
        d["config_schema"] = schema
    src = fixture_copy(tmp_path, "v1", edit, name="pkg-items")
    (src / "hello_world" / "plugin.py").write_text(PLUGIN_WITH_MODELS)
    return src


def _start(tmp_path, level, with_models=False, stored=None):
    host, pm = make(tmp_path, level)
    src = _models_package(tmp_path) if with_models else fixture_copy(tmp_path, "v1")
    install(pm, src)
    if stored is not None:
        pm.configure(D, stored)
    assert not pm.enable(D).startswith("parked")
    assert wait_for(lambda: pm.status(D) == "running")
    return host, pm


def _stored_bytes(tmp_path, level):
    found = sorted((tmp_path / f"state-{level}").rglob(f"{D}.json"))
    found = [p for p in found if p.parent.name == "config"]
    assert len(found) == 1, f"expected one stored config file, found {found}"
    return found[0].read_bytes()


def _try_configure(pm, bad):
    """Give the edit; whether it is refused is judged elsewhere."""
    try:
        pm.configure(D, bad)
    except Exception as e:  # noqa: BLE001 - the refusal type is not fixed by this test
        return e
    return None


GOOD = {"greeting": "kept"}
BAD = {"greeting": 42}
GOOD_ITEMS = {"greeting": "kept", "items": [{"name": "a", "size": 2}]}
BAD_ITEMS = {"greeting": "kept", "items": [{"name": "a", "size": 2},
                                            {"name": "b", "size": "big"}]}


# (1) refused, with the field named ----------------------------------------- #
@pytest.mark.parametrize("level", LEVELS)
def test_invalid_edit_is_refused_naming_the_field(tmp_path, level):
    host, pm = _start(tmp_path, level, stored=GOOD)
    try:
        with pytest.raises(Exception) as ei:
            pm.configure(D, BAD)
        assert "greeting" in str(ei.value)
    finally:
        pm.disable(D)


# (2) stored config unchanged, byte for byte -------------------------------- #
@pytest.mark.parametrize("level", LEVELS)
def test_invalid_edit_leaves_stored_config_byte_for_byte(tmp_path, level):
    host, pm = _start(tmp_path, level, stored=GOOD)
    try:
        before = _stored_bytes(tmp_path, level)
        _try_configure(pm, BAD)
        assert _stored_bytes(tmp_path, level) == before
        assert json.loads(before) == GOOD
    finally:
        pm.disable(D)


# (3) still runs, and starts again on the stored config --------------------- #
@pytest.mark.parametrize("level", LEVELS)
def test_plugin_still_runs_and_restarts_on_stored_config(tmp_path, level):
    host, pm = _start(tmp_path, level, stored=GOOD)
    try:
        _try_configure(pm, BAD)
        assert pm.status(D) == "running"
        assert [x["greeting"] for x in pongs(host.bus())] == ["kept"]
        pm.disable(D)
        assert not pm.enable(D).startswith("parked")
        assert wait_for(lambda: pm.status(D) == "running"), pm.status(D)
        assert [x["greeting"] for x in pongs(host.bus())] == ["kept"]
    finally:
        pm.disable(D)


# (4) control: a valid edit is stored and applied --------------------------- #
@pytest.mark.parametrize("level", LEVELS)
def test_valid_edit_is_stored_and_applied(tmp_path, level):
    host, pm = _start(tmp_path, level, stored=GOOD)
    try:
        assert _try_configure(pm, {"greeting": "new"}) is None
        assert json.loads(_stored_bytes(tmp_path, level)) == {"greeting": "new"}
        pm.disable(D)
        assert not pm.enable(D).startswith("parked")
        assert wait_for(lambda: pm.status(D) == "running"), pm.status(D)
        assert [x["greeting"] for x in pongs(host.bus())] == ["new"]
    finally:
        pm.disable(D)


# (5) the same, for an invalid entry in a list of models -------------------- #
@pytest.mark.parametrize("level", LEVELS)
def test_invalid_list_entry_is_refused_and_changes_nothing(tmp_path, level):
    host, pm = _start(tmp_path, level, with_models=True, stored=GOOD_ITEMS)
    try:
        before = _stored_bytes(tmp_path, level)
        with pytest.raises(Exception) as ei:
            pm.configure(D, BAD_ITEMS)
        assert "size" in str(ei.value)
        assert _stored_bytes(tmp_path, level) == before
        assert pm.status(D) == "running"
        pm.disable(D)
        assert not pm.enable(D).startswith("parked")
        assert wait_for(lambda: pm.status(D) == "running"), pm.status(D)
    finally:
        pm.disable(D)
