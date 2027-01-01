"""Acceptance tests for the rule grammar and the composebus.rules library (SPEC:BUS-RULE-GRAMMAR, revision 2.16).

One test per scenario, named by its x-test (test_scen_spe_*). The call shapes are those listed in
_api.py. Recency and timetable scenarios are in
test_rule_grammar_recency.py. The tests after the scenarios reach behaviour of the library that no scenario does;
test_rule_grammar_documents.py holds the emit value scenario and the grammar parts added since.
"""

import json
import os
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api import (  # noqa: E402
    HOUSE_ALARM_STEPS,
    HOUSE_ALARM_TRACE,
    HOUSE_ALARM_YAML,
    Arrived,
    alarm_inputs,
    current,
    line_of,
    live,
    last_values,
    load_yaml,
    need,
    norm,
    profile_from_yaml,
    refusal,
    rules,
    run_changes,
    run_trace,
    typed,
)

TEST_DIR = str(Path(__file__).resolve().parent)


def stage_sequence(pairs):
    """The values a machine published as its fact, in order (not the _why or _detail siblings)."""
    return [v for n, v in pairs if not (n.endswith("/_why") or n.endswith("/_detail")) and v != "idle"]


def house_alarm_objects():
    """The same house alarm as library objects, built in Python (IF-SPE-LIBRARY-CLASSES)."""
    data = load_yaml(HOUSE_ALARM_YAML)["state_profile"]
    sm = data["derive"]["house/alarm/state"]["state_machine"]
    machine = need("StateMachine").from_spec(sm)
    fact = need("Fact")(name="house/alarm/state", rule=machine)
    emit = need("Emit")(namespace="house/alarm/siren",
                        value={"state": {"namespace": "house/alarm/state", "default": "disarmed"}, "sound": "pulse"},
                        on={"house/alarm/state": {"becomes": "triggered"}}, once_per="10m")
    return need("Profile")(id="house-alarm", version=1, derive=[fact], emits=[emit])


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-ENGINE-CODE-SIZE
# ---------------------------------------------------------------------------------------------------------------

_BIG_HEAD = """state_profile:
  id: big
  version: 1
  derive:
"""

_BIG_RULE = """    house/r{i:03d}:
      cases:
        - if: {{house/in{i:03d}: "== on"}}
          then: "yes"
      otherwise: "no"
"""


def _profile_of_rules(n):
    return _BIG_HEAD + "".join(_BIG_RULE.format(i=i) for i in range(n))


_BIG_SAMPLE = _profile_of_rules(2)                          # the generated document, for the fixture key guard


def test_scen_spe_engine_code_size():
    # The 500-rule half only. The CI complexity ratchet half (tools/complexity_ratchet.py needs ruff, which is not
    # installed here and may not be installed) is not run by this test.
    n = 500
    profile = profile_from_yaml(_profile_of_rules(n))
    inputs = {f"house/in{i:03d}": live("on" if i % 2 == 0 else "off", 0.0) for i in range(n)}
    values = last_values(profile.evaluate(inputs, 0.0))
    assert len([name for name in values if not name.endswith("/_why")]) == n     # first call: every value
    for i in range(n):
        assert values[f"house/r{i:03d}"] == ("yes" if i % 2 == 0 else "no")


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-ONE-EVALUATOR (example 6 only: examples 1 to 4 live in spec-state-profile-engine-draft.lts, not here)
# ---------------------------------------------------------------------------------------------------------------

def test_scen_spe_one_evaluator():
    as_yaml = typed(run_changes(profile_from_yaml(HOUSE_ALARM_YAML), HOUSE_ALARM_TRACE))
    as_objects = typed(run_changes(house_alarm_objects(), HOUSE_ALARM_TRACE))
    assert as_yaml, "the YAML profile published nothing on the trace"
    assert as_objects == as_yaml, "the library objects and the YAML profile differ, message by message"


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-LIBRARY-STANDALONE-EVALUATE (the no-bus half; the engine half needs the engine host, not built here)
# ---------------------------------------------------------------------------------------------------------------

_STANDALONE_YAML = """
state_profile:
  id: standalone
  version: 1
  derive:
    house/x:
      cases:
        - if: {house/y: "== on"}
          then: "on"
      otherwise: "off"
"""

_STANDALONE_CODE = """
import sys, threading
sys.path.insert(0, {test_dir!r})
from _api import rules, profile_from_yaml, live
before_threads = threading.active_count()
before_modules = set(sys.modules)
import composebus.rules
assert threading.active_count() == before_threads, "importing or using composebus.rules started a thread"
engine = [m for m in set(sys.modules) - before_modules if "engine" in m]
assert not engine, "an engine module was imported: %r" % engine
profile = profile_from_yaml({document!r})
changes = profile.evaluate({{"house/y": live("on", 0.0)}}, 0.0)
assert isinstance(changes, list), changes
assert ("house/x", "on", "state") in [(c.name, c.value, c.kind) for c in changes], changes
assert threading.active_count() == before_threads, "evaluate started a thread"
print("OK")
"""


def test_scen_spe_library_standalone_evaluate():
    rules()  # surface ImportError first, in this process
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    code = _STANDALONE_CODE.format(test_dir=TEST_DIR, document=_STANDALONE_YAML)
    done = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().endswith("OK")


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-INJECTED-CLOCK
# ---------------------------------------------------------------------------------------------------------------

_CLOCK_YAML = """
state_profile:
  id: clock
  version: 1
  derive:
    house/door/held:
      cases:
        - if: {house/door: "== open", held_for: 10s}
          then: fired
      otherwise: idle
"""


def test_scen_spe_injected_clock():
    profile = profile_from_yaml(_CLOCK_YAML)
    door_open = {"house/door": live("open", 0.0)}
    fired = []
    fired += [v for n, v in norm(profile.evaluate(door_open, 0.0)) if v == "fired"]
    for _ in range(1000):  # the clock stays at 5 s: nothing may fire however often it is evaluated
        fired += [v for n, v in norm(profile.evaluate(door_open, 5.0)) if v == "fired"]
    assert fired == [], "held_for fired while the clock was stopped"
    fired_at_10 = [v for n, v in norm(profile.evaluate(door_open, 10.0)) if v == "fired"]
    assert fired_at_10 == ["fired"]


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-RULE-STATE-SAVE-RESTORE (held_for, a state machine, a latch and count_within; an override is not here)
# ---------------------------------------------------------------------------------------------------------------

_SAVE_YAML = """
state_profile:
  id: save
  version: 1
  derive:
    house/hold/door:
      cases:
        - if: {house/door: "== open", held_for: 10s}
          then: fired
      otherwise: idle
    house/alarm/mode:
      state_machine:
        first_phase: "off"
        phases: {"off": {}, "on": {}, done: {}}
        moves:
          - {exit: "off", enter: "on", if: {house/door: "== open"}}
          - {exit: "on", enter: done, after: 60s}
    house/latched:
      latch: {set: {house/set: "== on"}, reset: {house/reset: "== on"}}
    house/busy:
      count_within: {namespace: house/ping, within: 1h, at_least: 2}
"""


def _save_inputs(set_value="off", set_at=4.0, ping="a", ping_at=8.0):
    return {"house/door": live("open", 0.0), "house/set": live(set_value, set_at), "house/reset": live("off", 0.0),
            "house/ping": live(ping, ping_at)}


_SAVED_FACTS = {"house/hold/door", "house/alarm/mode", "house/latched", "house/busy"}


def test_scen_spe_rule_state_save_restore():
    door_open = _save_inputs()
    original = profile_from_yaml(_SAVE_YAML)
    start = _save_inputs(set_at=0.0, ping_at=0.0)
    seen = run_trace(original, [(0.0, start)])
    clear, quiet = current(seen, "house/latched"), current(seen, "house/busy")
    seen += run_trace(original, [(4.0, _save_inputs(set_value="on", ping="b", ping_at=4.0)), (8.0, door_open)])
    assert not [v for n, v in seen if v == "fired"], "held_for fired at 8 s"
    assert current(seen, "house/latched") != clear, "the latch did not set"
    assert current(seen, "house/busy") != quiet, "count_within did not reach its count"
    saved = json.loads(json.dumps(original.save_state()))    # the engine keeps it as JSON in rule_state

    stranger = profile_from_yaml(_SAVE_YAML.replace("id: save", "id: other"))
    refusal(lambda: stranger.restore_state(saved))           # another id is refused; another version restores per fact

    restored = profile_from_yaml(_SAVE_YAML)
    restored.restore_state(saved)
    at_9 = run_trace(restored, [(9.0, door_open)])
    unchanged = _SAVED_FACTS & {n for n, _ in at_9}
    assert not unchanged, f"a restored profile returned unchanged facts: {unchanged}"
    assert not [v for n, v in at_9 if v == "fired"], "held_for fired 1 s after the restore: the timer was reset"
    at_10 = run_trace(restored, [(10.0, door_open)])
    assert [v for n, v in at_10 if v == "fired"] == ["fired"], "held_for must fire at exactly 10 s"
    # the state machine's time in 'on' (entered at 0) also restores: done at 60, not 60 after the restore
    early = run_trace(restored, [(59.9, door_open)])
    assert current(early, "house/alarm/mode") != "done"
    at_60 = run_trace(restored, [(60.0, door_open)])
    assert current(at_60, "house/alarm/mode") == "done"


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-RULE-INSTANCING-BY-KEY
# ---------------------------------------------------------------------------------------------------------------

_LADDER_SPEC = {
    "first_phase": "idle",
    "phases": {"idle": {}, "warn": {"payload": {"level": 1}}, "escalate": {"payload": {"level": 2}},
               "terminal": {"payload": {"level": 3}}, "contained": {"payload": {"level": 0}}},
    "moves": [
        {"exit": "idle", "enter": "warn", "if": {"crisis/active": "== true"}},
        {"exit": "warn", "enter": "contained", "if": {"crisis/contained": "== true"}},
        {"exit": "warn", "enter": "escalate", "after": "60s"},
        {"exit": "escalate", "enter": "contained", "if": {"crisis/contained": "== true"}},
        {"exit": "escalate", "enter": "terminal", "after": "240s"},
    ],
}


def _crisis(active, contained="false", *, active_at=0.0, contained_at=0.0):
    return {"crisis/active": live(active, active_at), "crisis/contained": live(contained, contained_at)}


def test_scen_spe_rule_instancing_by_key():
    for kind in ("Fact", "Cases", "AllOf", "AnyOf", "NoneOf", "WorstOf", "CountOf", "StateMachine", "HeldFor",
                 "CountWithin", "Timetable"):
        assert callable(getattr(need(kind), "instance", None)), f"{kind} has no instance(key): every rule has one"
    template = need("StateMachine")(name="crisis/ladder", **_LADDER_SPEC)
    a = template.instance("fire-a")
    b = template.instance("fire-b")
    a_pairs = norm(a.evaluate(_crisis("true"), 0.0))           # fire-a's condition begins at 0
    b_pairs = norm(b.evaluate(_crisis("false"), 0.0))          # fire-b's has not begun
    assert stage_sequence(a_pairs) == ["warn"]
    base = "crisis/ladder/fire-a"
    assert [n for n, _ in a_pairs] == [base, f"{base}/_why", f"{base}/_detail"], a_pairs
    b_pairs = norm(b.evaluate(_crisis("true", active_at=30.0), 30.0))  # fire-b's condition begins at 30
    assert stage_sequence(b_pairs) == ["warn"], "fire-b must enter its first stage at 30 s"
    a_60 = norm(a.evaluate(_crisis("true"), 60.0))             # fire-a's own clock: escalate at 60
    assert stage_sequence(a_60) == ["escalate"]
    b_60 = norm(b.evaluate(_crisis("true", active_at=30.0), 60.0))
    assert "escalate" not in stage_sequence(b_60)              # fire-b is 30 s in
    many = [template.instance(f"k{i}") for i in range(10)]
    starts = [stage_sequence(norm(m.evaluate(_crisis("true"), 0.0))) for m in many]
    assert starts == [["warn"]] * 10, "ten keys give ten independent instances"


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-EVALUATION-DETERMINISM
# ---------------------------------------------------------------------------------------------------------------

_DETERMINISM_CODE = """
import sys, json
sys.path.insert(0, {test_dir!r})
from _api import profile_from_yaml, HOUSE_ALARM_YAML, HOUSE_ALARM_TRACE, run_changes, typed
out = typed(run_changes(profile_from_yaml(HOUSE_ALARM_YAML), HOUSE_ALARM_TRACE))
print(json.dumps(out, default=repr))
"""


def test_scen_spe_evaluation_determinism():
    rules()
    runs = []
    for seed in ("1", "2"):
        env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONDONTWRITEBYTECODE="1")
        done = subprocess.run([sys.executable, "-c", _DETERMINISM_CODE.format(test_dir=TEST_DIR)],
                              capture_output=True, text=True, env=env, timeout=120)
        assert done.returncode == 0, done.stderr[-2000:]
        runs.append(json.loads(done.stdout))
    assert runs[0], "the trace published nothing"
    assert runs[0] == runs[1], "two processes with different hash seeds differ"


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-THREE-VALUED-INPUTS (the existing binding half is run as the existing tests, unchanged; see the report)
# ---------------------------------------------------------------------------------------------------------------

_TV_YAML = """
state_profile:
  id: three-valued
  version: 1
  derive:
    ftl/jump_led:
      cases:
        - if: {ftl_coord_status: "!= committed"}
          then: lit
      otherwise: dark
      on_unknown: unknown
"""


def test_scen_spe_three_valued_inputs():
    # ftl_coord_status is never published, so it is absent from inputs: the predicate is unknown and the fact takes
    # on_unknown, declared or not. The library takes no namespace registry; "whatever the registry
    # holds" is an engine test.
    values = last_values(profile_from_yaml(_TV_YAML).evaluate({}, 0.0))
    assert values.get("ftl/jump_led") == "unknown", values
    undeclared = _TV_YAML.replace("      on_unknown: unknown\n", "")
    values = last_values(profile_from_yaml(undeclared).evaluate({}, 0.0))
    assert values.get("ftl/jump_led") == "unknown", values
    declared = _TV_YAML.replace("on_unknown: unknown", "on_unknown: blink")
    values = last_values(profile_from_yaml(declared).evaluate({}, 0.0))
    assert values.get("ftl/jump_led") == "blink", values


# ---------------------------------------------------------------------------------------------------------------
# REQ-SPE-SILENT-INPUT-VALUE
# ---------------------------------------------------------------------------------------------------------------

_SILENT_YAML = """
state_profile:
  id: silent
  version: 1
  derive:
    house/front_door/open:
      cases:
        - if: {house/door/sensor: "== open"}
          then: "open"
        - if: {house/door/sensor: "== closed"}
          then: "closed"
      otherwise: other
"""


def test_scen_spe_silent_input_value():
    # The freshness bound (3 x the interval, spec 109 REQ-BCC-STALENESS-TIMEOUT) is the host's: it marks the input
    # stale at that moment, and the fact must publish its on_unknown value at that same evaluation.
    profile = profile_from_yaml(_SILENT_YAML)
    fresh = {"house/door/sensor": live("open", 0.0)}
    pairs = []
    pairs += norm(profile.evaluate(fresh, 0.0))
    assert current(pairs, "house/front_door/open") == "open"
    pairs += norm(profile.evaluate(fresh, 29.0))
    assert current(pairs, "house/front_door/open") == "open"
    pairs += norm(profile.evaluate({"house/door/sensor": live("open", 0.0, verdict="stale")}, 30.0))
    assert current(pairs, "house/front_door/open") == "unknown", "a dead input must not keep its last value"


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-SCENE-AS-MODE-FACT
# ---------------------------------------------------------------------------------------------------------------------

_SCENE_YAML = """
state_profile:
  id: scene
  version: 1
  derive:
    heat/target:
      cases:
        - if: {house/scene: "== asleep"}
          then: "16"
      otherwise: "20"
    leaf/light:
      cases:
        - if: {house/scene: "== asleep"}
          then: dim
      otherwise: normal
"""

_SCENE_STEPS_YAML = """
state_profile:
  id: scene-steps
  version: 1
  derive:
    heat/target:
      cases:
        - if: {house/scene: "== asleep"}
          then: "16"
      otherwise: "20"
  scenes:
    asleep:
      steps:
        - {at: 0s, set: {heat/target: "16"}}
        - {at: 60s, set: {light/hall: off}}
"""


def test_scen_spe_scene_as_mode_fact():
    profile = profile_from_yaml(_SCENE_YAML)
    values = last_values(profile.evaluate({"house/scene": live("asleep", 0.0)}, 0.0))
    assert values.get("heat/target") == "16", "the profile derives the device target from the mode fact"
    assert values.get("leaf/light") == "dim", "a leaf reading the same fact acts on it by its own rule"
    # a scene declared with ordered, timed steps is refused as a whole; the grammar has no 'scenes' key, so the
    # refusal names it and its line
    error = refusal(lambda: profile_from_yaml(_SCENE_STEPS_YAML))
    line = line_of(_SCENE_STEPS_YAML, "  scenes:")
    assert (error.key, error.line) == ("state_profile.scenes", line), (error.key, error.line)


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-STATE-MACHINE-RULE
# ---------------------------------------------------------------------------------------------------------------------

def test_scen_spe_state_machine_rule():
    profile = profile_from_yaml(HOUSE_ALARM_YAML)
    # run 1: the house alarm, state and time entered after each step
    pairs = []
    for (now, inputs), (t, state, since) in zip(HOUSE_ALARM_TRACE, HOUSE_ALARM_STEPS):
        assert now == t
        pairs += norm(profile.evaluate(inputs, now))
        assert current(pairs, "house/alarm/state") == state, (now, state)
        why = current(pairs, "house/alarm/state/_why")
        assert why is not None and why["since"] == since, (now, why)

    # run 2: the entry door is unknown while armed: no transition fires, the fact keeps 'armed', _why names the input
    profile = profile_from_yaml(HOUSE_ALARM_YAML)
    pairs = []
    pairs += norm(profile.evaluate(alarm_inputs(True, "closed"), 0.0))
    pairs += norm(profile.evaluate(alarm_inputs(True, "closed"), 30.0))
    for now in (40.0, 70.0):
        inputs = alarm_inputs(True, "closed")
        inputs["house/entry_door/state"] = live("closed", 0.0, verdict="stale")
        pairs += norm(profile.evaluate(inputs, now))
        assert current(pairs, "house/alarm/state") == "armed", now
    why = current(pairs, "house/alarm/state/_why")
    assert why["inputs"]["house/entry_door/state"] == {"value": "closed", "verdict": "stale"}, why 

    # run 3: the entry door is unknown and a window opens: the unknown transition does not fire, the next one does
    profile = profile_from_yaml(HOUSE_ALARM_YAML)
    pairs = []
    pairs += norm(profile.evaluate(alarm_inputs(True, "closed"), 0.0))
    pairs += norm(profile.evaluate(alarm_inputs(True, "closed"), 30.0))
    inputs = alarm_inputs(True, "closed", window="open", at=Arrived(window=40.0))
    inputs["house/entry_door/state"] = live("closed", 0.0, verdict="stale")
    pairs += norm(profile.evaluate(inputs, 40.0))
    assert current(pairs, "house/alarm/state") == "triggered"
    assert current(pairs, "house/alarm/state/_why")["since"] == 40


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-FACT-CYCLE-REFUSAL
# ---------------------------------------------------------------------------------------------------------------------

_CYCLE_YAML = """
state_profile:
  id: cycle
  version: 1
  derive:
    house/a:
      cases:
        - if: {house/b: "== on"}
          then: "on"
      otherwise: "off"
    house/b:
      cases:
        - if: {house/a: "== on"}
          then: "on"
      otherwise: "off"
"""

_CHAIN_YAML = """
state_profile:
  id: chain
  version: 1
  derive:
    house/a:
      cases:
        - if: {house/x: "== on"}
          then: "on"
      otherwise: "off"
    house/b:
      cases:
        - if: {house/a: "== on"}
          then: "on"
      otherwise: "off"
"""


def test_scen_spe_fact_cycle_refusal():
    error = refusal(lambda: profile_from_yaml(_CYCLE_YAML))
    assert error.cycle == ["house/a", "house/b", "house/a"], error.cycle                  
    profile_from_yaml(_CHAIN_YAML)  # a chain with no cycle loads


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-UNKNOWN-KEY-REFUSAL (the profile half; the route-table half waits for its gate)
# ---------------------------------------------------------------------------------------------------------------------

# KEY is replaced by the misspelt key (line 14) or by the grammar's key (the corrected document).
_UNKNOWN_KEY_LINES = [
    "state_profile:",                                       # 1
    "  id: unknown-key",                                    # 2
    "  version: 1",                                         # 3
    "  derive:",                                             # 4
    "    house/front_door/state:",                          # 5
    "      cases:",                                         # 6
    '        - if: {house/door/sensor: "== open"}',       # 7
    '          then: "open"',                              # 8
    '      otherwise: "closed"',                              # 9
    "    house/front_door/verdict:",                        # 10
    "      cases:",                                         # 11
    '        - if: {house/front_door/state: "== open"}',  # 12
    "          then: alarm",                               # 13
    "      KEY: open",                                      # 14
    '      otherwise: "quiet"',                               # 15
]


def test_scen_spe_unknown_key_refusal():
    misspelt = "\n".join(line.replace("KEY", "on_unkown") for line in _UNKNOWN_KEY_LINES) + "\n"
    error = refusal(lambda: profile_from_yaml(misspelt))
    key = "state_profile.derive.house/front_door/verdict.on_unkown"
    assert (error.key, error.line) == (key, 14), (error.key, error.line)
    corrected = "\n".join(line.replace("KEY", "on_unknown") for line in _UNKNOWN_KEY_LINES) + "\n"
    profile_from_yaml(corrected)  # the corrected document validates


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-LADDER-STAGES
# ---------------------------------------------------------------------------------------------------------------------

_LADDER_PROFILE_YAML = """
state_profile:
  id: crisis-ladder
  version: 1
  derive:
    crisis/ladder:
      state_machine:
        first_phase: idle
        phases:
          idle: {}
          warn: {payload: {level: 1}}
          escalate: {payload: {level: 2}}
          terminal: {payload: {level: 3}}
          contained: {payload: {level: 0}}
        moves:
          - {exit: idle, enter: warn, if: {crisis/active: "== true"}}
          - {exit: warn, enter: contained, if: {crisis/contained: "== true"}}
          - {exit: warn, enter: escalate, after: 60s}
          - {exit: escalate, enter: contained, if: {crisis/contained: "== true"}}
          - {exit: escalate, enter: terminal, after: 240s}
"""


def test_scen_spe_ladder_stages():
    # run 1: 0 s, then the clock jumps to 400 s, then 401 s: one stage per evaluation, none skipped, then sticky
    profile = profile_from_yaml(_LADDER_PROFILE_YAML)
    pairs = []
    pairs += norm(profile.evaluate(_crisis("true"), 0.0))
    assert current(pairs, "crisis/ladder") == "warn"
    assert current(pairs, "crisis/ladder/_detail") == {"level": 1}
    pairs += norm(profile.evaluate(_crisis("true"), 400.0))
    assert current(pairs, "crisis/ladder") == "escalate", "one stage per evaluation: escalate, not terminal"
    assert current(pairs, "crisis/ladder/_detail") == {"level": 2}
    pairs += norm(profile.evaluate(_crisis("true"), 401.0))
    assert current(pairs, "crisis/ladder") == "terminal"
    assert current(pairs, "crisis/ladder/_detail") == {"level": 3}
    assert current(pairs, "crisis/ladder/_why")["since"] == 300
    pairs += norm(profile.evaluate(_crisis("true", contained="true", contained_at=500.0), 500.0))
    assert current(pairs, "crisis/ladder") == "terminal", "a terminal stage sticks"

    # run 2: the contained predicate holds after the first stage: the machine enters contained and stays there
    profile = profile_from_yaml(_LADDER_PROFILE_YAML)
    pairs = []
    pairs += norm(profile.evaluate(_crisis("true"), 0.0))
    pairs += norm(profile.evaluate(_crisis("true", contained="true", contained_at=10.0), 10.0))
    pairs += norm(profile.evaluate(_crisis("true", contained="false", contained_at=500.0), 500.0))
    assert current(pairs, "crisis/ladder") == "contained"
    assert current(pairs, "crisis/ladder/_detail") == {"level": 0}


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-EXAMPLE-CRISIS-LADDER (library only, no profile: IF-SPE-RULE-LADDER data as the spec writes it)
# ---------------------------------------------------------------------------------------------------------------------

def test_scen_spe_example_crisis_ladder():
    template = need("StateMachine")(name="crisis/ladder", **_LADDER_SPEC)
    c1 = template.instance("crisis-1")
    c2 = template.instance("crisis-2")
    c1_pairs = norm(c1.evaluate(_crisis("true"), 0.0))
    c1_pairs += norm(c1.evaluate(_crisis("true"), 400.0))   # the long tick: one stage only
    c1_pairs += norm(c1.evaluate(_crisis("true"), 401.0))
    contained = _crisis("true", contained="true", contained_at=500.0)
    c1_pairs += norm(c1.evaluate(contained, 500.0))         # terminal sticks
    assert stage_sequence(c1_pairs) == ["warn", "escalate", "terminal"]
    assert [v for n, v in c1_pairs if n.endswith("/_detail")][-1] == {"level": 3}

    c2_pairs = norm(c2.evaluate(_crisis("true"), 0.0))
    c2_pairs += norm(c2.evaluate(_crisis("true", contained="true", contained_at=10.0), 10.0))
    c2_pairs += norm(c2.evaluate(_crisis("true", contained="false", contained_at=20.0), 20.0))
    assert stage_sequence(c2_pairs) == ["warn", "contained"]
    assert {n.removesuffix("/_why").removesuffix("/_detail") for n, _ in c2_pairs} == {"crisis/ladder/crisis-2"}


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-EXAMPLE-HOUSE-ALARM (a profile; the siren is the emits block, once per 10 minutes)
# ---------------------------------------------------------------------------------------------------------------------

def test_scen_spe_example_house_alarm():
    profile = profile_from_yaml(HOUSE_ALARM_YAML)
    sirens = []
    for now, inputs in HOUSE_ALARM_TRACE:
        changes = profile.evaluate(inputs, now)
        names = [c.name for c in changes]
        for c in changes:
            assert c.kind == ("event" if c.name == "house/alarm/siren" else "state"), c
        if "house/alarm/state" in names and "house/alarm/state/_why" in names:
            assert names.index("house/alarm/state") < names.index("house/alarm/state/_why"), names
        if "house/alarm/siren" in names:
            sirens.append(now)
            payload = next(c.value for c in changes if c.name == "house/alarm/siren")
            assert payload == {"state": "triggered", "sound": "pulse"}, payload
            assert names.index("house/alarm/state") < names.index("house/alarm/siren"), names
    assert sirens == [70], "one siren on entering triggered; the second trigger at 180 is inside 10 minutes"


# ---------------------------------------------------------------------------------------------------------------------
# Behaviour with no scenario of its own
# ---------------------------------------------------------------------------------------------------------------------

_VERDICT_YAML = """
state_profile:
  id: verdicts
  version: 3
  derive:
    house/x:
      cases:
        - if: {house/sensor: "== open"}
          then: found
      otherwise: other
"""


def test_cases_predicate_reads_each_verdict_and_an_absent_input():
    for verdict, expected in [("fresh", "found"), ("stale", "unknown"), ("expired", "unknown"),
                              ("not_yet_judged", "unknown")]:
        profile = profile_from_yaml(_VERDICT_YAML)
        values = last_values(profile.evaluate({"house/sensor": live("open", 0.0, verdict=verdict)}, 0.0))
        assert values.get("house/x") == expected, (verdict, values)
        why = values["house/x/_why"]
        assert (why["profile"], why["version"], why["since"]) == ("verdicts", 3, 0.0), why
        assert why["inputs"]["house/sensor"] == {"value": "open", "verdict": verdict}, why

    # absent: never published, and left out of a later call after a fresh one
    values = last_values(profile_from_yaml(_VERDICT_YAML).evaluate({}, 0.0))
    assert values.get("house/x") == "unknown", values
    profile = profile_from_yaml(_VERDICT_YAML)
    values = last_values(profile.evaluate({"house/sensor": live("open", 0.0)}, 0.0))
    values.update(last_values(profile.evaluate({}, 1.0)))
    assert values["house/x"] == "unknown", "an absent input keeps no earlier value"
    assert values["house/x/_why"]["inputs"]["house/sensor"]["verdict"] == "unknown", values


_CORE_SCHEMA_YAML = """
state_profile:
  id: core-schema
  version: 1
  derive:
    house/lamp:
      cases:
        - if: {house/switch: "== on"}
          then: on
      otherwise: off
    house/answer:
      cases:
        - if: {house/reply: "== yes"}
          then: yes
      otherwise: no
    house/flag:
      cases:
        - if: {house/bool: "== true"}
          then: true
      otherwise: false
    house/machine:
      state_machine:
        first_phase: off
        phases: {off: {}, on: {}}
        moves:
          - {exit: off, enter: on, if: {house/switch: "== on"}}
"""


def test_unquoted_on_off_yes_no_stay_strings():
    def read(switch, reply, flag):
        inputs = {"house/switch": live(switch, 0.0), "house/reply": live(reply, 0.0), "house/bool": live(flag, 0.0)}
        values = last_values(profile_from_yaml(_CORE_SCHEMA_YAML).evaluate(inputs, 0.0))
        return [values.get(f"house/{name}") for name in ("lamp", "answer", "flag", "machine")]

    hit = read("on", "yes", True)                   # a bool input compares as "true" / "false"
    assert hit == ["on", "yes", True, "on"] and hit[2] is True, hit
    miss = read("off", "no", False)
    assert miss == ["off", "no", False, "off"] and miss[2] is False, miss


def test_emit_with_no_payload_has_an_empty_dict_value():
    payload = "value: {state: {namespace: house/alarm/state, default: disarmed}, sound: pulse}, "
    bare = HOUSE_ALARM_YAML.replace(payload, "")
    assert bare != HOUSE_ALARM_YAML
    changes = run_changes(profile_from_yaml(bare), HOUSE_ALARM_TRACE)
    sirens = [(c.value, c.kind) for c in changes if c.name == "house/alarm/siren"]
    assert sirens == [({}, "event")], sirens
