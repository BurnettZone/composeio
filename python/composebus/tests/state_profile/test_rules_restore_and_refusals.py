"""composebus.rules: restore_state across versions of one profile, and four requirements of
SPEC:BUS-RULE-GRAMMAR with a case each: the rules extra is declared, an unknown rule-kind key is refused by name, an
instanced timetable keeps its time zone, and _detail takes the fact's explain scope.
"""

import ast
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api import last_values, live, need, profile_from_yaml, refusal  # noqa: E402

_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

_HOLD = '    house/hold: {cases: [{if: {house/door: "== open", held_for: 10s}, then: fired}], otherwise: idle}\n'
_SEEN = '    house/seen: {cases: [{if: {house/motion: {seen_within: 1h}}, then: "yes"}], otherwise: "no"}\n'
_BELL = '    house/bell: {cases: [{if: {house/button: "== on"}, then: ring}], otherwise: quiet}\n'
_EMIT = '    - {namespace: house/chime, on: {house/bell: {becomes: ring}}, once_per: 10m, value: {sound: one}}\n'


_HEAD = "state_profile:\n  id: IDENT\n  version: VERSION\n  derive:\n"
_ONE_FACT = "state_profile:\n  id: a\n  version: 1\n  derive:\n    house/x:\n      explain: on\n      KIND: {}\n"


def _doc(*facts, version=1, emits=(), overrides="", ident="house"):
    text = _HEAD.replace("IDENT", ident).replace("VERSION", str(version)) + "".join(facts)
    if emits:
        text += "  emits:\n" + "".join(emits)
    return text + overrides


def _carried(old, new):
    """The state of `old`, through JSON as the engine keeps it, restored into a new profile of `new`."""
    profile = profile_from_yaml(new)
    profile.restore_state(json.loads(json.dumps(old.save_state())))
    return profile


def _at(profile, now, **values):
    inputs = {f"house/{name}": live(value, at) for name, (value, at) in values.items()}
    return last_values(profile.evaluate(inputs, now))


def _held_since_zero():
    old = profile_from_yaml(_doc(_HOLD, _BELL))
    assert _at(old, 0.0, door=("open", 0.0), button=("off", 0.0))["house/hold"] == "idle"
    _at(old, 8.0, door=("open", 0.0), button=("off", 0.0))
    return old


def test_another_profile_id_is_refused():
    old = _held_since_zero()
    stranger = profile_from_yaml(_doc(_HOLD, _BELL, ident="shed"))
    assert refusal(lambda: stranger.restore_state(old.save_state())).key == "profile"


def test_an_unchanged_fact_restores_exactly_under_another_version():
    new = _carried(_held_since_zero(), _doc(_HOLD, _BELL, version=2))
    at_9 = _at(new, 9.0, door=("open", 0.0), button=("off", 0.0))
    assert "house/hold" not in at_9 and "house/bell" not in at_9, at_9
    assert at_9["house/hold/_why"]["version"] == 2
    assert _at(new, 10.0, door=("open", 0.0), button=("off", 0.0))["house/hold"] == "fired"


def test_a_new_fact_starts_fresh():
    new = _carried(_held_since_zero(), _doc(_HOLD, _BELL, _SEEN, version=2))
    at_9 = _at(new, 9.0, door=("open", 0.0), button=("off", 0.0))
    assert at_9["house/seen"] == "unknown" and "house/hold" not in at_9, at_9


def test_a_changed_fact_starts_fresh_and_the_rest_keep_their_state():
    changed = _HOLD.replace("then: fired", "then: gone")
    new = _carried(_held_since_zero(), _doc(changed, _BELL, version=2))
    at_10 = _at(new, 10.0, door=("open", 0.0), button=("off", 0.0))
    assert at_10["house/hold"] == "idle", "the timer of a changed rule starts at the first evaluation after the swap"
    assert "house/bell" not in at_10
    assert _at(new, 20.0, door=("open", 0.0), button=("off", 0.0))["house/hold"] == "gone"


def test_a_change_of_on_unknown_alone_is_a_change_of_the_definition():
    changed = _HOLD.replace("otherwise: idle}", "otherwise: idle, on_unknown: idle}")
    new = _carried(_held_since_zero(), _doc(changed, _BELL, version=2))
    assert _at(new, 10.0, door=("open", 0.0), button=("off", 0.0))["house/hold"] == "idle"


def test_a_removed_facts_state_is_dropped_and_the_restore_succeeds():
    new = _carried(_held_since_zero(), _doc(_BELL, version=2))
    assert "house/hold" not in new.save_state()["facts"]
    assert "house/bell" not in _at(new, 9.0, button=("off", 0.0))


def test_data_that_is_not_of_the_saved_shape_is_refused_and_nothing_is_restored():
    old = _held_since_zero()
    for key, spoil in (("facts", lambda s: s.pop("clock")),
                       ("house/bell", lambda s: s["facts"]["house/bell"].pop("nodes"))):
        state = old.save_state()
        spoil(state)
        new = profile_from_yaml(_doc(_HOLD, _BELL))
        fresh = new.save_state()
        assert refusal(lambda: new.restore_state(state)).key == key
        assert new.save_state() == fresh


def test_the_watch_clock_restores_even_when_every_fact_changed():
    old = profile_from_yaml(_doc(_SEEN))
    _at(old, 0.0)
    for minute in range(10, 70, 10):
        _at(old, minute * 60.0)
    saved = old.save_state()["clock"]
    new = _carried(old, _doc(_SEEN.replace('then: "yes"', "then: here"), version=2))
    clock = new.save_state()["clock"]
    assert (clock["watched_until"], clock["unwatched_until"]) == (saved["watched_until"], saved["unwatched_until"])
    assert _at(new, 3660.0)["house/seen"] == "no", "the window is watched in full: no new first watch"


def test_a_names_counted_time_restores_and_a_new_name_starts_fresh():
    old = profile_from_yaml(_doc(_SEEN))
    _at(old, 100.0, motion=("on", 100.0))
    door = _SEEN.replace("house/seen:", "house/came:").replace("house/motion", "house/door")
    new = _carried(old, _doc(_SEEN.replace('then: "yes"', "then: here"), door, version=2))
    assert new.save_state()["clock"]["counted"] == {"house/motion": 100.0}
    after = _at(new, 160.0)
    assert after["house/seen"] == "here" and after["house/came"] == "unknown", after


def test_a_saved_name_no_fact_reads_is_dropped():
    old = profile_from_yaml(_doc(_SEEN, _BELL))
    _at(old, 100.0, motion=("on", 100.0), button=("off", 100.0))
    new = _carried(old, _doc(_BELL, version=2))
    assert new.save_state()["clock"]["counted"] == {}


def _rung():
    old = profile_from_yaml(_doc(_BELL, emits=[_EMIT]))
    assert "house/chime" in _at(old, 0.0, button=("on", 0.0))
    _at(old, 1.0, button=("off", 1.0))
    return old


def test_an_unchanged_emit_keeps_its_last_fired_time():
    new = _carried(_rung(), _doc(_BELL, version=2, emits=[_EMIT]))
    assert "house/chime" not in _at(new, 60.0, button=("on", 60.0)), "once_per still holds"


def test_a_changed_emit_starts_fresh():
    new = _carried(_rung(), _doc(_BELL, version=2, emits=[_EMIT.replace("sound: one", "sound: two")]))
    assert _at(new, 60.0, button=("on", 60.0))["house/chime"] == {"sound": "two"}


def test_an_emit_keeps_its_time_when_another_emit_is_added_before_it():
    other = '    - {namespace: house/lamp, on: {house/bell: {becomes: ring}}, once_per: 10m}\n'
    new = _carried(_rung(), _doc(_BELL, version=2, emits=[other, _EMIT]))
    rung = _at(new, 60.0, button=("on", 60.0))
    assert "house/lamp" in rung and "house/chime" not in rung, rung


_ALLOW = '  overrides:\n    house/bell: {origin: local, allowed: [ring, quiet], max_for: 1h}\n'


@pytest.mark.parametrize("new_doc, held", [
    (_doc(_BELL, version=2, overrides=_ALLOW), True),
    (_doc(_BELL.replace("otherwise: quiet", "otherwise: still"), version=2, overrides=_ALLOW), False),
    (_doc(_BELL, version=2), False),
    (_doc(_BELL, version=2, overrides=_ALLOW.replace("[ring, quiet]", "[quiet]")), False),
], ids=["unchanged", "changed-fact", "no-longer-declared", "value-no-longer-allowed"])
def test_an_override_goes_with_its_unchanged_fact_while_it_is_still_declared(new_doc, held):
    old = profile_from_yaml(_doc(_BELL, overrides=_ALLOW))
    old.override("house/bell", "ring", origin="local", now=0.0)
    assert _at(old, 1.0, button=("off", 0.0))["house/bell"] == "ring"
    new = _carried(old, new_doc)
    _at(new, 2.0, button=("off", 0.0))
    assert (new.save_state()["facts"]["house/bell"]["fact"]["value"] == "ring") is held


def test_the_rules_extra_is_declared_with_its_requirement():
    text = _PYPROJECT.read_text(encoding="utf-8")        # read as text: tomllib is not in Python 3.10
    section = re.search(r"^\[project\.optional-dependencies\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    extras = dict(re.findall(r"^(\w+)\s*=\s*(\[.*\])\s*$", section[1], re.M))
    assert "rules" in extras, f"no rules extra among {sorted(extras)}"
    assert ast.literal_eval(extras["rules"]) == ["PyYAML>=6.0"]


@pytest.mark.parametrize("kind", ["casse", "schedule", "statemachine"])
def test_an_unknown_rule_kind_key_is_refused_by_name_at_its_line(kind):
    error = refusal(lambda: profile_from_yaml(_ONE_FACT.replace("KIND", kind)))
    assert (error.key, error.line) == (f"state_profile.derive.house/x.{kind}", 7)


_NOON = datetime(2026, 7, 1, 11, 30, tzinfo=timezone.utc).timestamp()          # 12:30 in London
_WINDOWS = {"windows": [{"opens": "12:00", "closes": "13:00", "then": True}]}


def test_an_instanced_timetable_keeps_its_time_zone():
    rule = need("Timetable").from_spec(_WINDOWS, name="lunch", timezone="Europe/London").instance("k")
    assert last_values(rule.evaluate({}, _NOON))["lunch/k"] is True


def test_an_instanced_timetable_fact_of_a_profile_keeps_the_profiles_zone():
    timetable = need("Timetable").from_spec(_WINDOWS, name="lunch")
    fact = need("Fact")(name="house/lunch", rule=timetable)
    need("Profile")(id="a", version=1, derive=[fact], timezone="Europe/London")
    assert last_values(fact.instance("k").evaluate({}, _NOON))["house/lunch/k"] is True


_STEPS = """state_profile:
  id: a
  version: 1
  derive:
    house/m:
      explain: EXPLAIN
      state_machine:
        first_phase: a
        phases: {a: {payload: {level: 1}}, b: {}}
        moves: [{exit: a, enter: b, after: 60s}]
"""


@pytest.mark.parametrize("explain, scope, why", [("on", "default", True), ("local", "local", True),
                                                ("off", "default", False)])
def test_detail_takes_the_facts_explain_scope(explain, scope, why):
    profile = profile_from_yaml(_STEPS.replace("EXPLAIN", explain))
    changes = {c.name: c for c in profile.evaluate({}, 0.0)}
    assert "house/m/_detail" in changes, sorted(changes)
    assert (changes["house/m/_detail"].scope, changes["house/m/_detail"].value) == (scope, {"level": 1})
    assert ("house/m/_why" in changes) is why


def test_reordered_predicates_never_take_each_others_saved_state():
    one, two = 'house/a: {becomes: x}', 'house/b: {becomes: y}'
    rule = "    house/both: {cases: [{if: {ONE, TWO}, then: both}], otherwise: none}\n"
    old = profile_from_yaml(_doc(rule.replace("ONE", one).replace("TWO", two)))
    _at(old, 0.0, a=("x", 0.0), b=("y", 0.0))
    new = _carried(old, _doc(rule.replace("ONE", two).replace("TWO", one), version=2))
    assert new.save_state()["facts"]["house/both"]["fact"]["published"] is False, "it starts fresh"
