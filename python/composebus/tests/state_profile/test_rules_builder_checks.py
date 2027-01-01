"""Builder's checks of composebus.rules for what the acceptance tests do not reach (SPEC:BUS-RULE-GRAMMAR r2.16).

The wall-clock scan of REQ-SPE-INJECTED-CLOCK ("a scan of composebus.rules asserts no call that reads the wall
clock"), with a planted control; and the parts of the library that no acceptance test exercises: the
chain, count_within without at_least and on an event name, the library's overrides, the ladder short form, an
input's kind and the unwatched window of count_within, Change.scope and the PyYAML extra.
"""

import ast
import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api import current, last_values, live, need, profile_from_yaml, refusal, rules, run_trace  # noqa: E402

_CLOCK_CALLS = {"time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "process_time",
                "localtime", "gmtime", "ctime", "asctime", "sleep"}
_CLOCK_READERS = {"now", "utcnow", "today"}


def _tail(node):
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)


def clock_reads(source, filename="<planted>"):
    """Every place in `source` that imports the time module or reads a clock through datetime."""
    found = []
    for node in ast.walk(ast.parse(source, filename)):
        if isinstance(node, ast.Import) and any(a.name == "time" for a in node.names):
            found.append((filename, node.lineno, "import time"))
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            found.append((filename, node.lineno, "from time import"))
        elif isinstance(node, ast.Attribute) and node.attr in _CLOCK_READERS and _tail(node.value) in ("datetime",
                                                                                                       "date"):
            found.append((filename, node.lineno, node.attr))
        elif isinstance(node, ast.Attribute) and node.attr in _CLOCK_CALLS and _tail(node.value) == "time":
            found.append((filename, node.lineno, node.attr))
    return found


def test_the_rules_module_reads_no_clock():
    here = Path(rules().__file__).parent                     # the files of the module imported, not a path guessed
    files = sorted(here.glob("*.py"))
    assert len(files) >= 5, f"the scan found {len(files)} files under {here}: it must see the module"
    found = [hit for f in files for hit in clock_reads(f.read_text(encoding="utf-8"), f.name)]
    assert found == [], found


def test_the_clock_scan_reports_a_planted_read():
    planted = ("import time\nimport datetime as dt\nfrom time import monotonic\n"
               "a = time.time()\nb = dt.datetime.now()\nc = dt.date.today()\nd = dt.datetime.utcnow()\n")
    kinds = sorted(kind for _, _, kind in clock_reads(planted))
    assert kinds == ["from time import", "import time", "now", "time", "today", "utcnow"], kinds
    assert clock_reads("def f(tick):\n    return tick.now + dt.datetime.fromtimestamp(0).year\n") == []


_CHAIN_YAML = """
state_profile:
  id: chain
  version: 1
  derive:
    tank/label:
      chain:
        namespace: tank/raw
        steps:
          - {linear: {in_range: [0, 1023], out_range: [0, 100]}}
          - {threshold: [{above: 80, emit: high}, {above: 20, emit: mid}]}
    tank/mode:
      chain:
        namespace: tank/code
        steps:
          - {lookup: {"1": run, "2": stop}}
"""


def test_chain_reuses_the_built_transforms_and_a_miss_suppresses():
    profile = profile_from_yaml(_CHAIN_YAML)
    values = last_values(profile.evaluate({"tank/raw": live(1000, 0.0), "tank/code": live(1, 0.0)}, 0.0))
    assert (values["tank/label"], values["tank/mode"]) == ("high", "run"), values
    values = last_values(profile.evaluate({"tank/raw": live(10, 1.0), "tank/code": live(9, 1.0)}, 1.0))
    assert "tank/label" not in values and "tank/mode" not in values, values   # both suppressed: no change
    values = last_values(profile.evaluate({"tank/raw": live(500, 2.0)}, 2.0))
    assert (values["tank/label"], values["tank/mode"]) == ("mid", "unknown"), values


_COUNT_YAML = """
state_profile:
  id: counts
  version: 1
  derive:
    door/changes:
      count_within: {namespace: door/state, within: 60s}
    bell/rings:
      count_within: {namespace: bell/press, within: 60s}
"""


def test_count_within_counts_changes_of_a_state_and_arrivals_of_an_event():
    profile = profile_from_yaml(_COUNT_YAML)
    counts = {}
    counts.update(last_values(profile.evaluate({}, 0.0)))       # the watching starts: both windows are watched from 60
    for now in (100.0, 110.0, 120.0):
        press = {**live("pressed", now), "kind": "event"}       # the same value each time: every arrival counts
        counts.update(last_values(profile.evaluate({"door/state": live("open", now), "bell/press": press}, now)))
    assert (counts["door/changes"], counts["bell/rings"]) == (1, 3), counts
    counts.update(last_values(profile.evaluate({}, 175.0)))
    assert (counts["door/changes"], counts["bell/rings"]) == (0, 1), counts


def test_an_input_with_no_kind_is_a_state_and_the_kind_state_says_the_same():
    profile = profile_from_yaml(_COUNT_YAML)
    profile.evaluate({}, 0.0)
    counts = {}
    for now in (100.0, 110.0):
        inputs = {"door/state": {**live("open", now), "kind": "state"}, "bell/press": live("pressed", now)}
        counts.update(last_values(profile.evaluate(inputs, now)))
    assert (counts["door/changes"], counts["bell/rings"]) == (1, 1), counts


def test_count_within_is_unknown_only_while_its_window_is_unwatched():
    profile = profile_from_yaml(_COUNT_YAML)
    assert last_values(profile.evaluate({}, 0.0))["door/changes"] == "unknown"
    assert "door/changes" not in last_values(profile.evaluate({}, 59.0))                 # still unwatched
    assert last_values(profile.evaluate({}, 60.0))["door/changes"] == 0                  # watched, and silent: 0
    assert "door/changes" not in last_values(profile.evaluate({}, 900.0))
    assert last_values(profile.evaluate({}, 2000.0))["door/changes"] == "unknown"        # a span over 15 minutes


_ENOUGH_YAML = """
state_profile:
  id: enough
  version: 1
  derive:
    door/busy:
      count_within: {namespace: door/state, within: 60s, at_least: 2}
"""


def test_count_within_reads_true_from_counted_arrivals_over_an_unwatched_window():
    profile = profile_from_yaml(_ENOUGH_YAML)
    first = last_values(profile.evaluate({"door/state": live("open", 0.0)}, 0.0))
    assert first["door/busy"] == "unknown", first                                        # one of two, unwatched
    assert last_values(profile.evaluate({"door/state": live("closed", 5.0)}, 5.0))["door/busy"] is True


_LADDER_SHORT_YAML = """
state_profile:
  id: ladder-short
  version: 1
  derive:
    crisis/ladder:
      ladder:
        if: {crisis/active: "== true"}
        stages:
          - {phase: warn, after: 0s, payload: {level: 1}}
          - {phase: escalate, after: 60s, payload: {level: 2}}
          - {phase: terminal, after: 300s, payload: {level: 3}}
        contained: {crisis/contained: "== true"}
"""


def _crisis(active, contained="false"):
    return {"crisis/active": live(active, 0.0), "crisis/contained": live(contained, 0.0)}


def test_ladder_short_form_expands_into_the_state_machine():
    profile = profile_from_yaml(_LADDER_SHORT_YAML)
    pairs = run_trace(profile, [(0.0, _crisis("true")), (400.0, _crisis("true")), (401.0, _crisis("true"))])
    stages = [v for n, v in pairs if n == "crisis/ladder"]
    assert stages == ["warn", "escalate", "terminal"], stages
    why = current(pairs, "crisis/ladder/_why")
    assert (why["since"], why["expanded_from"], why["rule"]) == (300.0, "ladder", "state_machine:terminal"), why
    assert current(pairs, "crisis/ladder/_detail") == {"level": 3}
    contained = profile_from_yaml(_LADDER_SHORT_YAML)
    pairs = run_trace(contained, [(0.0, _crisis("true")), (10.0, _crisis("true", "true")), (900.0, _crisis("true"))])
    assert current(pairs, "crisis/ladder") == "contained"
    error = refusal(lambda: profile_from_yaml(_LADDER_SHORT_YAML.replace("{phase: warn,", "{name: warn,")))
    assert error.key == "state_profile.derive.crisis/ladder.ladder.stages[0].name", error.key


_EXPLAIN_YAML = """
state_profile:
  id: explain
  version: 1
  derive:
    a/on:
      any_of: [x]
    a/local:
      any_of: [x]
      explain: local
    a/off:
      any_of: [x]
      explain: "off"
"""


def test_a_change_carries_its_scope_and_explain_local_is_a_local_why():
    changes = profile_from_yaml(_EXPLAIN_YAML).evaluate({"x": live("true", 0.0)}, 0.0)
    assert {c.name: c.scope for c in changes} == {
        "a/on": "default", "a/on/_why": "default", "a/local": "default", "a/local/_why": "local", "a/off": "default"}
    assert need("Change")("n", 1, "state").scope == "default"


_BARE_YAML = "state_profile: {id: a, version: 1}"


def test_without_pyyaml_from_yaml_names_the_extra_and_the_rest_needs_none(monkeypatch):
    reader = importlib.import_module("composebus.rules._yaml")
    monkeypatch.setattr(reader, "_loader_class", None)
    monkeypatch.setitem(sys.modules, "yaml", None)              # `import yaml` now raises ImportError
    profile = need("Profile")
    with pytest.raises(ImportError, match=r"composebus\[rules\]"):
        profile.from_yaml(_BARE_YAML)
    built = profile.from_spec({"state_profile": {"id": "a", "version": 1, "derive": {"a/x": {"any_of": ["x"]}}}})
    assert last_values(built.evaluate({"x": live("true", 0.0)}, 0.0))["a/x"] is True


_OVERRIDE_YAML = """
state_profile:
  id: overrides
  version: 1
  derive:
    register/a/target:
      cases:
        - if: {house/heat: "== on"}
          then: open
      otherwise: closed
  overrides:
    register/a/target: {origin: local, allowed: [open, closed], max_for: 4h}
"""


def test_override_holds_for_its_time_survives_a_restore_and_is_refused_outside_its_declaration():
    profile = profile_from_yaml(_OVERRIDE_YAML)
    heat_on = {"house/heat": live("on", 0.0)}
    assert last_values(profile.evaluate(heat_on, 0.0))["register/a/target"] == "open"
    assert profile.override("register/a/target", "closed", origin="local", max_for="1h", now=10.0) == 3610.0
    values = last_values(profile.evaluate(heat_on, 20.0))
    assert (values["register/a/target"], values["register/a/target/_why"]["rule"]) == ("closed", "override:local")
    restored = profile_from_yaml(_OVERRIDE_YAML)
    restored.restore_state(json.loads(json.dumps(profile.save_state())))
    assert "register/a/target" not in last_values(restored.evaluate(heat_on, 3600.0))
    assert last_values(restored.evaluate(heat_on, 3610.0))["register/a/target"] == "open"    # it ended
    for value, origin, length in (("ajar", "local", None), ("open", "rule", None), ("open", "local", "5h")):
        refusal(lambda: profile.override("register/a/target", value, origin=origin, max_for=length, now=30.0))
    profile.clear_override("register/a/target", origin="local", now=40.0)
    assert last_values(profile.evaluate(heat_on, 50.0))["register/a/target"] == "open"


_CORE_YAML = """
state_profile:
  id: core
  version: 012
  timezone: America/New_York
  modes:
    house/night:
      timetable:
        windows:
          - {days: [fri], opens: 22:00, closes: 06:30, then: on}
        otherwise: off
"""


def test_yaml_is_read_with_the_1_2_core_schema_and_refusals_name_their_line():
    profile = profile_from_yaml(_CORE_YAML)
    assert profile.version == 12                           # 1.1 reads 012 as octal 10
    assert profile.save_state()["version"] == 12
    duplicate = _CORE_YAML.replace("  id: core\n", "  id: core\n  id: again\n")
    error = refusal(lambda: profile_from_yaml(duplicate))
    assert error.line == 4, (error.line, str(error))
    remote = _CORE_YAML.replace("  id: core\n", "  id: core\n  pause: {switch: x}\n")
    error = refusal(lambda: profile_from_yaml(remote))
    assert (error.key, error.line) == ("state_profile.pause", 4) and "boundary-not-built" in str(error)


def test_a_class_built_in_python_mirrors_its_yaml():
    machine = need("StateMachine")(name="m", first_phase="a", phases={"a": {}, "b": {}},
                                   moves=[{"exit": "a", "enter": "b", "after": "5s"}])
    assert last_values(machine.evaluate({}, 0.0))["m"] == "a"
    assert last_values(machine.evaluate({}, 5.0))["m"] == "b"
    error = refusal(lambda: need("StateMachine")(name="m", first_phase="c", phases={"a": {}}, moves=[]))
    assert error.key == "first_phase", error.key
