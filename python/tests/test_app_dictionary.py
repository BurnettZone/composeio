"""The ComposeApp command dictionary: one test per scenario of build step 1, and their controls.

[SPEC:CXC-AGENT-DOOR] (spec 103). Each `test_scen_*` is named for its scenario. A refusal's
check is a function of its own, and `test_negative_control` runs it again with a fault planted
(the refusal taken away), where it MUST fail: a check that cannot fail is not a check.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap

import pytest

from ._door_baseline_apps import BaselineApp, config_app, record, record_all
from ._door_hub import Hub

from composeio import app_dictionary
from composeio.app import ArgSpec, ComposeApp, DictionaryError
from composeio.app_conformance import check
from composeio.bus import ComposeIOBus

HERE = os.path.dirname(os.path.abspath(__file__))
MODE = ArgSpec("mode", "enum", human="The mode to switch to.", values=["idle", "setup", "running"])
Failed = pytest.fail.Exception


def set_mode(app, **options):
    return app.command("set_mode", [MODE], human="Switches the tester between modes.",
                       agent="switch the tester's mode", **options)


class Bench(ComposeApp):
    APP_ID = "tester"

    def __init__(self, declare=None, **kw):
        super().__init__(**kw)
        self.declare, self.seen = declare or (lambda app: set_mode(app)), []

    def setup(self):
        self.declare(self)

    def on_command(self, name, args, caller):
        self.seen.append((name, args, caller))


class Asker(Bench):
    def answer(self, name, args, caller):
        return {"mode": "running"}


def started(app, hub=None):
    hub = hub or Hub()
    app.connect_transport_instance("hub", hub.port("app"))
    app.start()
    return app, hub


def peer(hub, name="peer"):
    bus = ComposeIOBus(bus_id=name)
    bus.attach_connector(hub.port(name), "global")
    bus.start(announce_time=False)
    return bus


def refusals(hub):
    return [m["data"] for m in hub.log if m["ns"].endswith("/cmd/_refused")]


def entry(hub, app_id="tester"):
    return hub.retained[f"_dict/{app_id}"]["val"]


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-PRESENCE
# --------------------------------------------------------------------------------------- #
def _baseline():
    with open(os.path.join(HERE, "door_no_dictionary_baseline.json"), encoding="utf-8") as f:
        return json.load(f)


def test_scen_door_dict_presence_none():
    """An app with no command is byte for byte what it was on origin/main: what it puts on the
    broker, what it subscribes to, both buses' logs, its namespaces; and conformance is clean."""
    baseline = _baseline()
    assert baseline["recorded_from"].startswith("origin/main ")
    assert record_all() == baseline["apps"]
    for app in (BaselineApp(), config_app()):
        assert check(app) == []
    app, hub = started(BaselineApp())
    assert not any(m["ns"].startswith("_dict/") for m in hub.log)
    assert app.status()["dictionary"] == {"commands": [], "revision": 0, "warnings": [], "refused": {}}
    app.stop()


def test_presence_control_one_command_changes_the_recording():
    """The instrument can fail: the same app with ONE command no longer equals the baseline."""
    class WithOne(BaselineApp):
        def setup(self):
            super().setup()
            set_mode(self)

        def on_command(self, name, args, caller):
            pass

    got = record(WithOne())
    assert got != _baseline()["apps"]["programmatic"]
    assert any(m["ns"] == "_dict/baseline-app" for m in got["broker"])


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-DECLARATION
# --------------------------------------------------------------------------------------- #
def _check_duplicate():
    app = ComposeApp("tester")
    first = set_mode(app)
    with pytest.raises(DictionaryError) as refused:
        app.command("set_mode", [], human="Another.", agent="another")
    assert refused.value.code == "duplicate-command" and refused.value.command == "set_mode"
    assert app._commands["set_mode"] is first


def test_scen_door_dict_declaration_duplicate():
    _check_duplicate()


def _check_default_out_of_range():
    app = ComposeApp("tester")
    level = ArgSpec("level", "int", human="The level.", min=0, max=10, default=11)
    with pytest.raises(DictionaryError) as refused:
        app.command("set_level", [level], human="Sets the level.", agent="set the level")
    assert refused.value.code == "bad-arg" and refused.value.command == "set_level"
    assert "level" in refused.value.text and "outside" in refused.value.text
    assert app._commands == {}


def test_scen_door_dict_declaration_default_out_of_range():
    _check_default_out_of_range()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-VIEWS
# --------------------------------------------------------------------------------------- #
def _line_of(n_chars):
    """A command whose derived line is exactly n_chars long."""
    head = "go() — "
    return head, "x" * (n_chars - len(head))


def _check_line_too_long():
    app = ComposeApp("tester")
    head, phrase = _line_of(161)
    with pytest.raises(DictionaryError) as refused:
        app.command("go", human="Goes.", agent=phrase)
    assert refused.value.code == "agent-line-too-long"
    assert "161" in refused.value.text and "160" in refused.value.text
    head, phrase = _line_of(160)
    assert len(app.command("go", human="Goes.", agent=phrase).line) == 160


def test_scen_door_dict_views_line_too_long(monkeypatch, caplog):
    _check_line_too_long()
    # The cap lowered after declaration: start() WARNS and starts; it never refuses for it.
    app = Bench(declare=lambda a: None)
    set_mode(app)
    monkeypatch.setattr(app_dictionary, "AGENT_LINE_MAX", 40)
    with caplog.at_level(logging.WARNING, logger="composeio.app"):
        started(app)
    warned = [r for r in caplog.records if "dictionary warning" in r.getMessage()]
    assert len(warned) == 1 and "set_mode" in warned[0].getMessage()
    assert str(len(app._commands["set_mode"].line)) in warned[0].getMessage()
    assert [w["code"] for w in app.status()["dictionary"]["warnings"]] == ["agent-line-too-long"]
    assert app.status()["started"]
    app.stop()


def test_scen_door_dict_views_derived_line():
    assert set_mode(ComposeApp("tester")).line == "set_mode(mode:idle|setup|running) — switch the tester's mode"


def _set_level(app):
    return app.command("set_level", [
        ArgSpec("level", "int", human="The output level.", min=0, max=10, default=5),
        ArgSpec("ramp", "float", human="Ramp time.", required=False, min=0, max=1),
        ArgSpec("label", "str", human="A label.", required=False, max_len=40),
        ArgSpec("note", "str", human="A note.", required=False),
    ], human="Sets the output level.", agent="set the output level")


def test_scen_door_dict_views_ranges_and_defaults():
    app = Bench(declare=_set_level)
    spec = _set_level(ComposeApp("tester"))
    assert spec.line == ("set_level(level:int[0..10]=5, ramp?:float[0..1], label?:str[..40], "
                         "note?:str) — set the output level")
    started(app)
    human = app.dictionary()["commands"][0]
    assert human["human"] == "Sets the output level."
    assert human["args"][0] == {"name": "level", "type": "int", "required": False, "default": 5,
                                "min": 0, "max": 10, "human": "The output level."}
    assert human["args"][2]["max_len"] == 40 and "max_len" not in human["args"][3]
    hub = app._transports["hub"].hub
    sender = peer(hub)
    sender.publish_state("tester/cmd/set_level", {"note": "n" * 300}, source="console-widget")
    sender.publish_state("tester/cmd/set_level", {"label": "l" * 41}, source="console-widget")
    assert app.seen == [("set_level", {"level": 5, "note": "n" * 300}, "console-widget")]
    assert [r["reason"] for r in refusals(hub)] == ["bad-args"] and "label" in refusals(hub)[0]["detail"]
    app.stop()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-TELL-NAMESPACE
# --------------------------------------------------------------------------------------- #
def _check_retained_copy(hub):
    hub.place_retained("tester/cmd/set_mode", {"mode": "running"}, source="agent-a1")
    app, _ = started(Bench(), hub)
    assert app.seen == []
    assert app.external_bus.get_namespace("tester/cmd/set_mode").retained_dropped == 1
    app.stop()


def test_scen_door_tell_namespace_retained_copy():
    _check_retained_copy(Hub())


def _check_bad_args():
    app, hub = started(Bench())
    peer(hub).publish_state("tester/cmd/set_mode", {"mode": "idle", "speed": 3}, source="agent-a1")
    assert app.seen == []
    assert len(refusals(hub)) == 1
    assert refusals(hub)[0]["reason"] == "bad-args" and "speed" in refusals(hub)[0]["detail"]
    assert app.status()["dictionary"]["refused"] == {"bad-args": 1}
    app.stop()


def test_scen_door_tell_namespace_bad_args():
    _check_bad_args()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-ANNOUNCE
# --------------------------------------------------------------------------------------- #
def test_scen_door_dict_announce_lifecycle():
    """Start, a change refused while running, stop, a changed setup(), start, stop."""
    extra = []

    def declare(app):
        set_mode(app)
        app.command("blink", human="Blinks once.", agent="blink the lamp")
        for name in extra:
            app.command(name, human="Resets.", agent="reset the tester")
    app, hub = started(Bench(declare=declare))
    first = entry(hub)
    assert (first["revision"], len(first["commands"]), first["gone"]) == (1, 2, False)
    with pytest.raises(DictionaryError) as late:
        app.command("reset", human="Resets.", agent="reset the tester")
    assert late.value.code == "after-start" and entry(hub) == first
    app.stop()
    assert (entry(hub)["revision"], entry(hub)["gone"]) == (2, True)
    extra.append("reset")
    started(app, hub)
    second = entry(hub)
    assert (second["revision"], len(second["commands"]), second["gone"]) == (3, 3, False)
    assert second["digest"] != first["digest"]
    app.stop()
    last = entry(hub)
    assert (last["revision"], last["gone"], last["commands"]) == (4, True, [])
    late = hub.port("late")
    late.start()
    seen = []
    late.subscribe_all(seen.append)
    late.subscribe("_dict/tester", None)
    assert [(m.value["gone"], m.retained) for m in seen] == [(True, True)]


def _check_declared_after_start():
    """A change of the dictionary after start() is refused LOUDLY, and nothing changes."""
    app, hub = started(Bench())
    before = entry(hub)
    for change in (lambda: app.command("reset", human="Resets.", agent="reset the tester"),
                   lambda: app.remove_command("set_mode")):
        with pytest.raises(DictionaryError) as refused:
            change()
        assert refused.value.code == "after-start"
    assert entry(hub) == before and list(app._commands) == ["set_mode"]
    app.stop()


def test_scen_door_dict_declaration_after_start(caplog):
    with caplog.at_level(logging.ERROR, logger="composeio.app"):
        _check_declared_after_start()
    assert any("dictionary refused: after-start" in r.getMessage() for r in caplog.records)


def _check_nothing_dropped_at_stop():
    """setup()'s commands are declared again at each start(); one declared before start()
    outside setup() is kept over the restart, never dropped without notice."""
    app = Bench()
    app.command("blink", human="Blinks once.", agent="blink the lamp")
    for _run in range(2):
        app, hub = started(app)
        assert sorted(c["name"] for c in entry(hub)["commands"]) == ["blink", "set_mode"]
        app.stop()


def test_nothing_declared_is_dropped_at_stop():
    _check_nothing_dropped_at_stop()


def _check_health_every_start():
    """`<root>/health` at EVERY start(), and the tells received again after a restart."""
    app, hub = started(Bench())
    for run in range(2):
        if run:
            mark = len(hub.log)
            started(app, hub)
            assert any(m["ns"] == "tester/health" for m in hub.log[mark:]), "no health at this start"
        peer(hub, f"peer-{run}").publish_state("tester/cmd/set_mode", {"mode": "idle"}, source="agent-a1")
        assert len(app.seen) == run + 1, f"the tell of run {run} was not received"
        app.stop()
    assert hub.retained["tester/health"]["val"] == {"ok": True}


def test_health_is_published_at_every_start():
    _check_health_every_start()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-HANDLERS
# --------------------------------------------------------------------------------------- #
class NoAnswer(Bench):
    """Declares a tell and an ask; overrides only on_command."""

    def setup(self):
        set_mode(self)
        self.command("report", kind="ask", human="Reports.", agent="report the mode")


def _check_handlers_missing():
    hub = Hub()
    app = NoAnswer()
    app.connect_transport_instance("hub", hub.port("app"))
    with pytest.raises(DictionaryError) as refused:
        app.start()
    assert refused.value.code == "no-handler" and refused.value.commands == ("report",)
    assert app._started is False
    assert hub.log == []


def test_scen_door_dict_handlers_missing(caplog):
    with caplog.at_level(logging.ERROR, logger="composeio.app"):
        _check_handlers_missing()
    assert any("dictionary refused: no-handler" in r.getMessage() for r in caplog.records)


def test_health_is_state_at_start():
    app, hub = started(Bench())
    assert hub.retained["tester/health"]["val"] == {"ok": True}
    app.stop()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-CALLER-POLICY
# --------------------------------------------------------------------------------------- #
def _policy_app(app):
    set_mode(app)
    app.command("reset", human="Resets.", agent="reset the tester", agent_callable=False)


def _check_caller_policy():
    app, hub = started(Bench(declare=_policy_app))
    sender = peer(hub)
    sender.publish_state("tester/cmd/set_mode", {"mode": "setup"}, source="agent-a1")
    sender.publish_state("tester/cmd/reset", {}, source="agent-a1")
    sender.publish_state("tester/cmd/reset", {}, source="console-widget")
    assert app.seen == [("set_mode", {"mode": "setup"}, "agent-a1"), ("reset", {}, "console-widget")]
    assert [(r["command"], r["caller"], r["reason"]) for r in refusals(hub)] == [
        ("reset", "agent-a1", "not-agent-callable")]
    assert app._commands["set_mode"].agent_callable is True
    app.stop()


def test_scen_door_dict_caller_policy_default_and_refusal():
    _check_caller_policy()


class _Stopper(Bench):
    def on_stop(self):
        peer(self._transports["hub"].hub, "late").publish_state(
            "tester/cmd/set_mode", {"mode": "idle"}, source="agent-a1")


def _check_stopping():
    app, hub = started(_Stopper())
    app.stop()
    assert app.seen == [] and [r["reason"] for r in refusals(hub)] == ["app-stopping"]


def test_a_tell_while_stopping_is_refused():
    _check_stopping()


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-CONFORMANCE
# --------------------------------------------------------------------------------------- #
def _fixture(declare, handlers=True):
    base = Asker if handlers else ComposeApp

    class Fixture(base):
        APP_ID = "tester"

        def __init__(self):
            ComposeApp.__init__(self)
            self.seen = []

        def setup(self):
            declare(self)
    return Fixture()


def _long_verb(app):
    app.command("report_every_single_thing_now", kind="ask", human="Reports.", agent="report")


DEFECTS = {
    "duplicate-command": lambda a: (set_mode(a), set_mode(a)),
    "bad-arg": lambda a: a.command("x", [ArgSpec("n", "int", human="N.", min=5, max=1)], human="X.", agent="x"),
    "missing-view": lambda a: a.command("x", human="", agent="x"),
    "agent-line-too-long": lambda a: a.command("x", human="X.", agent="x" * 200),
    "bad-topic": lambda a: a.command("x", human="X.", agent="x", namespace="tester/+/x"),
    "bad-command": lambda a: a.command("x", kind="get", human="X.", agent="x"),
    "announce-too-large": lambda a: [a.command(f"c{i}", human="h" * 3000, agent="c") for i in range(30)],
    "verb-too-long": lambda a: (_long_verb(a), a.__setattr__("_layer1_owner", lambda: object())),
    "duplicate-verb": lambda a: (a.command("one", kind="ask", human="One.", agent="one", verb="tester_x"),
                                 a.command("two", kind="ask", human="Two.", agent="two", verb="tester_x"),
                                 a.__setattr__("_layer1_owner", lambda: object())),
    "ask-without-host": lambda a: a.command("report", kind="ask", human="Reports.", agent="report"),
}


def _check_conformance_each_defect():
    for code, declare in DEFECTS.items():
        codes = [f["code"] for f in check(_fixture(declare))]
        assert codes == [code], (code, codes)
    assert [f["code"] for f in check(_fixture(set_mode, handlers=False))] == ["no-handler"]
    assert check(_fixture(set_mode)) == []
    assert check(ComposeApp("tester")) == []


REFUSED_AT_DECLARATION = ("duplicate-command", "bad-arg", "missing-view", "agent-line-too-long",
                          "bad-topic", "bad-command", "announce-too-large")


def _check_refused_at_declaration(code):
    with pytest.raises(DictionaryError) as refused:
        DEFECTS[code](_fixture(lambda a: None))
    assert refused.value.code == code


@pytest.mark.parametrize("code", REFUSED_AT_DECLARATION)
def test_each_declaration_rule_refuses_at_command(code):
    _check_refused_at_declaration(code)


def test_scen_door_dict_conformance_each_defect():
    _check_conformance_each_defect()
    assert set(DEFECTS) | {"no-handler"} == set(app_dictionary.DECLARATION_CODES + app_dictionary.APP_CODES)


def test_conformance_command_line_exit_codes(tmp_path):
    (tmp_path / "fixture_apps.py").write_text(textwrap.dedent("""
        from composeio.app import ArgSpec, ComposeApp
        class Clean(ComposeApp):
            APP_ID = "clean"
            def setup(self):
                self.command("go", human="Goes.", agent="go")
            def on_command(self, name, args, caller):
                pass
        class Bare(ComposeApp):
            APP_ID = "bare"
        class NoHandler(ComposeApp):
            APP_ID = "nohandler"
            def setup(self):
                self.command("go", human="Goes.", agent="go")
    """))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), *sys.path])}
    run = lambda target, *more: subprocess.run(  # noqa: E731
        [sys.executable, "-m", "composeio.app_conformance", f"fixture_apps:{target}", *more],
        capture_output=True, text=True, env=env, timeout=60)
    assert run("Clean").returncode == 0 and run("Bare").returncode == 0
    out = tmp_path / "app-conformance.json"
    refused = run("NoHandler", "--out", str(out))
    assert refused.returncode == 1
    assert [f["code"] for f in json.loads(out.read_text())["findings"]] == ["no-handler"]
    assert run("Missing").returncode == 2


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-DICT-YAML
# --------------------------------------------------------------------------------------- #
YAML = """
app:
  id: tester
  commands:
    - name: set_mode
      human: Switches the tester between modes.
      agent: switch the tester's mode
      args:
        - {name: mode, type: enum, values: [idle, setup, running], human: The mode to switch to.}
"""


def test_scen_door_dict_yaml_same_digest(tmp_path):
    path = tmp_path / "tester.compose.yaml"
    path.write_text(YAML)
    from_yaml, hub_yaml = started(Bench.from_config(str(path)))
    in_code, hub_code = started(Bench())
    assert entry(hub_yaml) == entry(hub_code)
    assert entry(hub_yaml)["digest"] == entry(hub_code)["digest"]
    from_yaml.stop(), in_code.stop()
    bad = tmp_path / "bad.compose.yaml"
    bad.write_text(YAML.replace("type: enum", "type: enum, colour: red"))
    with pytest.raises(DictionaryError) as refused:
        Bench.from_config(str(bad))
    assert refused.value.code == "bad-arg"


# --------------------------------------------------------------------------------------- #
# REQ-DOOR-ASK-BINDING: the one scenario of it that needs no layer 1
# --------------------------------------------------------------------------------------- #
def test_scen_door_ask_binding_no_layer1_owner():
    def declare(app):
        app.command("report", kind="ask", human="Reports the mode.", agent="report the mode")
        app.command("blink", human="Blinks once.", agent="blink the lamp")

    class Lamp(Asker):
        def on_command(self, name, args, caller):
            self.publish_health()   # what blink did, as the app's state

        def health(self):
            return {"ok": True, "blinks": len(self.seen) + 1}

    app, hub = started(Lamp(declare=declare))
    assert app._started is True
    assert [(f["code"], f["command"]) for f in check(app)] == [("ask-without-host", "report")]
    assert hub.retained["tester/health"]["val"]["ok"] is True
    peer(hub).publish_state("tester/cmd/blink", {}, source="agent-a1")
    assert hub.retained["tester/health"]["val"]["blinks"] == 1
    assert entry(hub)["commands"][0]["verb"] == "tester_report"
    app.stop()


# --------------------------------------------------------------------------------------- #
# The negative controls: each refusal's check, run with its refusal planted away, must FAIL.
# --------------------------------------------------------------------------------------- #
def _no_findings(*_a, **_k):
    return []


def _accept_any(spec, value):
    return dict(value) if isinstance(value, dict) else {}, ""


class _LosesRetainedMark(Hub):
    def __init__(self):
        super().__init__()

    def port(self, name):
        port = super().port(name)
        real = port.deliver
        port.deliver = lambda wire, retained: real(wire, retained=False)
        return port


CONTROLS = {
    "duplicate-command": (_check_duplicate, lambda mp: mp.setattr("composeio.app.command_findings", _no_findings)),
    "bad-arg": (_check_default_out_of_range,
                lambda mp: mp.setattr(app_dictionary, "_default_rule", lambda arg: "")),
    "agent-line-too-long": (_check_line_too_long, lambda mp: mp.setattr(app_dictionary, "AGENT_LINE_MAX", 10_000)),
    "retained-copy": (lambda: _check_retained_copy(_LosesRetainedMark()), lambda mp: None),
    "bad-args": (_check_bad_args, lambda mp: mp.setattr("composeio.app.check_args", _accept_any)),
    "no-handler": (_check_handlers_missing, lambda mp: mp.setattr(ComposeApp, "_has_handler", lambda s, k: True)),
    "not-agent-callable": (_check_caller_policy,
                           lambda mp: mp.setattr(ComposeApp, "_screen_tell",
                                                 lambda s, spec, v, c: (v, "", ""))),
    "conformance": (_check_conformance_each_defect,
                    lambda mp: mp.setattr(ComposeApp, "_dictionary_findings", lambda s: [])),
}


CONTROLS["app-stopping"] = (_check_stopping, CONTROLS["not-agent-callable"][1])


def _health_first_start_only(mp):
    """Planted: health published at the first start() of an app only."""
    real = ComposeApp.publish_health

    def once(self):
        if not getattr(self, "_planted_health_done", False):
            self._planted_health_done = True
            real(self)
    mp.setattr(ComposeApp, "publish_health", once)


def _tells_not_resubscribed(mp):
    """A restart that keeps the old subscription record: no tell reaches the new transport."""
    real = ComposeApp._withdraw_dictionary

    def keep(self):
        topics = set(self._subscribed_tells)
        real(self)
        self._subscribed_tells |= topics
    mp.setattr(ComposeApp, "_withdraw_dictionary", keep)


def _drop_all_at_stop(mp):
    """Planted: every command not from from_config cleared at stop()."""
    real = ComposeApp._withdraw_dictionary

    def drop(self):
        self._setup_commands = set(self._commands)
        real(self)
    mp.setattr(ComposeApp, "_withdraw_dictionary", drop)


CONTROLS["health-every-start"] = (_check_health_every_start, _health_first_start_only)
CONTROLS["tells-after-restart"] = (_check_health_every_start, _tells_not_resubscribed)
CONTROLS["after-start"] = (_check_declared_after_start,
                           lambda mp: mp.setattr(ComposeApp, "_refuse_after_start", lambda s, n: None))
CONTROLS["kept-over-restart"] = (_check_nothing_dropped_at_stop, _drop_all_at_stop)


def _no_declaration_rules(mp):
    mp.setattr("composeio.app.command_findings", _no_findings)
    mp.setattr(ComposeApp, "_admission_findings", lambda s, spec: [])


for _code in REFUSED_AT_DECLARATION:
    CONTROLS[f"declaration-{_code}"] = ((lambda c=_code: _check_refused_at_declaration(c)),
                                        _no_declaration_rules)


@pytest.mark.parametrize("refusal", sorted(CONTROLS))
def test_negative_control(refusal, monkeypatch):
    run, plant = CONTROLS[refusal]
    plant(monkeypatch)
    with pytest.raises((AssertionError, Failed)):
        run()
