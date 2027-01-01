"""Acceptance tests for the profile document of spec revision 2.16 (SPEC:BUS-RULE-GRAMMAR): the emit value scenario,
and the grammar parts that no scenario reaches.

The call shapes are those of _api.py.
"""

import datetime as dt
import sys
from pathlib import Path

from zoneinfo import ZoneInfo


sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api import (  # noqa: E402
    last_values,
    line_of,
    live,
    need,
    profile_from_yaml,
    refusal,
)


def events(changes):
    return [(c.name, c.value) for c in changes if c.kind == "event"]


def at(now, **names):
    """Inputs that all arrived at `now`; a keyword house__door is the name house/door."""
    return {name.replace("__", "/"): live(value, now) for name, value in names.items()}


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-EMIT-VALUE-NAME: the name an emit value entry points at, at the emit and at load
# ---------------------------------------------------------------------------------------------------------------------

_EMIT_VALUE_YAML = """
state_profile:
  id: emit-value
  version: 1
  derive:
    house/door/alarm:
      cases:
        - if: {house/door/state: "== open"}
          then: open
        - if: {house/door/battery: "< 20"}
          then: low
      otherwise: closed
      on_unknown: closed
  emits:
    - namespace: house/door/alert
      value: {door: {namespace: house/door/state, default: closed}, battery: {namespace: house/door/battery, default: 100}, level: high, meta: {namespace: x, extra: 1}}
      on: {house/door/alarm: {becomes: open}}
"""


def test_scen_spe_emit_value_name():
    profile = profile_from_yaml(_EMIT_VALUE_YAML)
    first = profile.evaluate({}, 0.0)
    assert last_values(first).get("house/door/alarm") == "closed" and not events(first), first
    literal = {"level": "high", "meta": {"namespace": "x", "extra": 1}}
    opened = events(profile.evaluate(at(1.0, house__door__state="open"), 1.0))
    assert opened == [("house/door/alert", {"door": "open", "battery": 100, **literal})], opened
    closed = profile.evaluate(at(2.0, house__door__state="closed"), 2.0)
    assert last_values(closed).get("house/door/alarm") == "closed" and not events(closed), closed
    battery = at(3.0, house__door__battery=40)
    assert not events(profile.evaluate({**battery, **at(2.0, house__door__state="closed")}, 3.0))
    again = events(profile.evaluate({**battery, **at(4.0, house__door__state="open")}, 4.0))
    assert again == [("house/door/alert", {"door": "open", "battery": 40, **literal})], again

    # a name the profile neither declares nor reads refuses the whole profile, naming the entry
    bad = _EMIT_VALUE_YAML.replace("level: high", "where: {namespace: house/nowhere}, level: high")
    assert bad != _EMIT_VALUE_YAML
    error = refusal(lambda: profile_from_yaml(bad))
    assert (error.key, error.line) == ("state_profile.emits[0].value.where", line_of(bad, "value:")), \
        (error.key, error.line)


_EMIT_STALE_YAML = """
state_profile:
  id: emit-stale
  version: 1
  derive:
    house/door/alarm:
      cases:
        - if: {house/door/state: "== open"}
          then: open
        - if: {house/door/battery: "< 20"}
          then: low
      otherwise: closed
  emits:
    - namespace: house/door/alert
      value: {bare: {namespace: house/door/battery}, defaulted: {namespace: house/door/battery, default: 100}, nest: {deep: {namespace: house/door/battery, default: 7}}, blank: {namespace: "", default: 1}}
      on: {house/door/alarm: {becomes: open}}
"""


def test_emit_value_reads_a_stale_value_and_sends_null_without_a_default():
    literal = {"blank": {"namespace": "", "default": 1}}

    def opened(**battery):
        """The events of the step from closed to open, the battery input (if any) passed on both."""
        profile = profile_from_yaml(_EMIT_STALE_YAML)
        profile.evaluate({**at(0.0, house__door__state="closed"), **battery}, 0.0)
        return events(profile.evaluate({**at(1.0, house__door__state="open"), **battery}, 1.0))

    never = opened()
    assert never == [("house/door/alert", {"bare": None, "defaulted": 100, "nest": {"deep": 7}, **literal})], never
    sent = opened(**{"house/door/battery": live(40, 0.0, verdict="stale")})
    assert sent == [("house/door/alert", {"bare": 40, "defaulted": 40, "nest": {"deep": 40}, **literal})], sent


# ---------------------------------------------------------------------------------------------------------------------
# list positions in ProfileError.key
# ---------------------------------------------------------------------------------------------------------------------

_LIST_PATH_YAML = """
state_profile:
  id: list-path
  version: 1
  timezone: America/New_York
  derive:
    house/x:
      cases:
        - {if: {house/a: "== on"}, then: p}
        - {if: {house/a: "== off"}, then: q}
      otherwise: r
    house/m:
      state_machine:
        first_phase: one
        phases: {one: {}, two: {}}
        moves:
          - {exit: one, enter: two, if: {house/a: "== on"}}
          - {exit: two, enter: one, after: 10s}
    "a.b":
      cases:
        - {if: {house/a: "== on"}, then: p}
      otherwise: r
      on_unknown: r
  modes:
    house/w:
      timetable:
        windows:
          - {days: [fri], opens: "01:00", closes: "02:00", then: p}
        otherwise: r
"""

# (text in the document, its misspelt form, the key the refusal names)
_LIST_PATH_FAULTS = [
    ("then: q}", "then: q, thne: q}", "state_profile.derive.house/x.cases[1].thne"),
    ("after: 10s}", "after: 10s, aftr: 10s}", "state_profile.derive.house/m.state_machine.moves[1].aftr"),
    ('closes: "02:00", then: p}', 'closes: "02:00", then: p, thne: p}',
     "state_profile.modes.house/w.timetable.windows[0].thne"),
    ("on_unknown: r", "on_unkown: r", 'state_profile.derive."a.b".on_unkown'),
]


def test_a_list_position_is_bracketed_and_a_dotted_segment_quoted():
    profile_from_yaml(_LIST_PATH_YAML)                          # control: the document is good
    for good, misspelt, key in _LIST_PATH_FAULTS:
        bad = _LIST_PATH_YAML.replace(good, misspelt)
        assert bad.count(misspelt) == 1, misspelt
        error = refusal(lambda: profile_from_yaml(bad))
        assert (error.key, error.line) == (key, line_of(bad, misspelt)), (error.key, error.line)


# ---------------------------------------------------------------------------------------------------------------------
# a cycle of three starts at the smallest name and follows the reads edges
# ---------------------------------------------------------------------------------------------------------------------

# declared c, a, b; a reads c, c reads b, b reads a
_THREE_CYCLE_YAML = """
state_profile:
  id: three-cycle
  version: 1
  derive:
    house/c:
      cases:
        - {if: {house/b: "== on"}, then: "on"}
      otherwise: "off"
    house/a:
      cases:
        - {if: {house/c: "== on"}, then: "on"}
      otherwise: "off"
    house/b:
      cases:
        - {if: {house/a: "== on"}, then: "on"}
      otherwise: "off"
"""


def test_a_three_fact_cycle_is_named_along_the_reads_edges():
    error = refusal(lambda: profile_from_yaml(_THREE_CYCLE_YAML))
    assert error.cycle == ["house/a", "house/c", "house/b", "house/a"], error.cycle


# ---------------------------------------------------------------------------------------------------------------------
# latch, worst_of, count_within, reassert
# ---------------------------------------------------------------------------------------------------------------------

_LATCH_YAML = """
state_profile:
  id: short-form
  version: 1
  derive:
    house/smoke/held:
      latch: {set: {house/smoke: "== on"}, reset: {house/ack: "== on"}}
"""


def test_a_latch_holds_from_set_until_reset():
    profile = profile_from_yaml(_LATCH_YAML)
    values = last_values(profile.evaluate(at(0.0, house__smoke="off", house__ack="off"), 0.0))
    clear = values["house/smoke/held"]
    values.update(last_values(profile.evaluate(at(1.0, house__smoke="on", house__ack="off"), 1.0)))
    latched = values["house/smoke/held"]
    assert latched != clear, values
    assert values["house/smoke/held/_why"]["expanded_from"] == "latch", values  # the short form is named
    held = last_values(profile.evaluate(at(2.0, house__smoke="off", house__ack="off"), 2.0))
    assert held.get("house/smoke/held", latched) == latched, held
    reset = last_values(profile.evaluate(at(3.0, house__smoke="off", house__ack="on"), 3.0))
    assert reset.get("house/smoke/held") == clear, reset


_WORST_YAML = """
state_profile:
  id: worst
  version: 1
  derive:
    house/stop_light:
      worst_of: {of: [a/light, b/light, c/light], order: [green, amber, red]}
"""


def test_worst_of_takes_the_last_in_the_declared_order():
    profile = profile_from_yaml(_WORST_YAML)
    steps = [(("green", "green", "green"), "green"), (("green", "amber", "green"), "amber"),
             (("red", "amber", "green"), "red"), (("green", "green", "amber"), "amber")]
    for now, ((a, b, c), expected) in enumerate(steps):
        values = last_values(profile.evaluate(at(float(now), a__light=a, b__light=b, c__light=c), float(now)))
        assert values.get("house/stop_light") == expected, (now, values)


_COUNT_YAML = """
state_profile:
  id: count
  version: 1
  derive:
    house/busy:
      count_within: {namespace: house/door, within: 60s, at_least: 3}
"""


def test_count_within_reaches_its_count_and_loses_it_after_the_window():
    profile = profile_from_yaml(_COUNT_YAML)
    seen = {}
    read = []
    for now, door in [(0.0, "open"), (10.0, "closed"), (20.0, "open"), (30.0, "closed"), (100.0, "closed")]:
        sent = min(now, 30.0)                                   # at 100 s the host still holds the message of 30 s
        seen.update(last_values(profile.evaluate({"house/door": live(door, sent)}, now)))
        read.append(seen["house/busy"])
    assert read[1] == read[0], ("two arrivals are under the count", read)
    assert read[3] != read[0], ("the count was not reached", read)
    assert read[4] != read[3], ("no arrival is left inside the window", read)


_REASSERT_YAML = """
state_profile:
  id: reassert
  version: 1
  derive:
    house/x:
      cases:
        - if: {house/y: "== on"}
          then: "on"
      otherwise: "off"
      reassert: 30s
"""


def test_reassert_is_a_key_of_a_fact_and_the_library_returns_changes_only():
    profile = profile_from_yaml(_REASSERT_YAML)
    assert last_values(profile.evaluate(at(0.0, house__y="on"), 0.0)).get("house/x") == "on"
    later = profile.evaluate(at(0.0, house__y="on"), 31.0)      # the reassert itself is the engine's
    assert later == [], later
    bad = _REASSERT_YAML.replace("reassert:", "reasert:")
    error = refusal(lambda: profile_from_yaml(bad))
    assert error.key == "state_profile.derive.house/x.reasert", error.key


# ---------------------------------------------------------------------------------------------------------------------
# IF-SPE-RULE-CASES and IF-SPE-RULE-ROLL-UP: the predicates and roll-ups no scenario reaches
# ---------------------------------------------------------------------------------------------------------------------

_PREDICATE_YAML = """
state_profile:
  id: predicates
  version: 1
  derive:
    house/listed:
      cases:
        - {if: {house/mode: {in: [home, guest]}}, then: "yes"}
      otherwise: "no"
    house/quiet:
      cases:
        - {if: {house/mode: {verdict: stale}}, then: "yes"}
      otherwise: "no"
    house/edge:
      cases:
        - {if: {house/door: {becomes: open}}, then: "yes"}
      otherwise: "no"
"""


def test_predicates_in_verdict_and_becomes():
    profile = profile_from_yaml(_PREDICATE_YAML)
    first = last_values(profile.evaluate(at(0.0, house__mode="guest", house__door="closed"), 0.0))
    assert [first.get(f"house/{n}") for n in ("listed", "quiet", "edge")] == ["yes", "no", "no"], first
    door = at(1.0, house__door="open")
    mode = {"house/mode": live("away", 1.0, verdict="stale")}
    second = {**first, **last_values(profile.evaluate({**door, **mode}, 1.0))}
    assert (second["house/quiet"], second["house/edge"]) == ("yes", "yes"), second
    mode = at(2.0, house__mode="away")
    third = {**second, **last_values(profile.evaluate({**door, **mode}, 2.0))}
    assert [third[f"house/{n}"] for n in ("listed", "quiet", "edge")] == ["no", "no", "no"], third


_ROLL_UP_YAML = """
state_profile:
  id: roll-ups
  version: 1
  derive:
    ship/all:
      all_of: [engines/ok, pumps/ok, {fuel/level: "> 0"}]
      on_unknown: held
    ship/any:
      any_of: [engines/ok, pumps/ok]
      on_unknown: held
    ship/none:
      none_of: [engines/ok, pumps/ok]
      on_unknown: held
    ship/count:
      count_of: [engines/ok, pumps/ok, {fuel/level: "> 0"}]
"""


def test_roll_ups_over_names_and_predicates():
    def read(**inputs):
        return last_values(profile_from_yaml(_ROLL_UP_YAML).evaluate(at(0.0, **inputs), 0.0))

    full = read(engines__ok=True, pumps__ok=True, fuel__level=5)
    assert [full.get(f"ship/{n}") for n in ("all", "any", "none", "count")] == [True, True, False, 3], full
    dry = read(engines__ok=False, pumps__ok=False, fuel__level=0)
    assert [dry.get(f"ship/{n}") for n in ("all", "any", "none", "count")] == [False, False, True, 0], dry
    one_true = read(engines__ok=True)                           # a true operand decides any_of and none_of
    assert [one_true.get(f"ship/{n}") for n in ("all", "any", "none")] == ["held", True, False], one_true
    one_false = read(engines__ok=False)                         # a false operand decides all_of
    assert [one_false.get(f"ship/{n}") for n in ("all", "any", "none")] == [False, "held", "held"], one_false


# ---------------------------------------------------------------------------------------------------------------------
# the rule field of _why
# ---------------------------------------------------------------------------------------------------------------------

_ZONE = "America/New_York"

_WHY_YAML = """
state_profile:
  id: why-rules
  version: 1
  timezone: America/New_York
  derive:
    house/x:
      cases:
        - {if: {house/a: "== one"}, then: p}
        - {if: {house/a: "== two"}, then: q}
      otherwise: r
    house/any:
      any_of: [house/flag]
    house/m:
      state_machine:
        first_phase: idle
        phases: {idle: {}, busy: {}}
        moves:
          - {exit: idle, enter: busy, if: {house/a: "== two"}}
  modes:
    house/w:
      timetable:
        windows:
          - {days: [fri], opens: "01:00", closes: "02:00", then: early}
          - {days: [fri], opens: "22:00", closes: "23:00", then: late}
        otherwise: day
"""


def _why_rules(a, when):
    values = last_values(profile_from_yaml(_WHY_YAML).evaluate(at(when, house__a=a, house__flag=True), when))
    return [values[f"house/{n}/_why"]["rule"] for n in ("x", "any", "m", "w")]


def test_why_names_the_deciding_rule():
    late = dt.datetime(2027, 1, 1, 22, 30, tzinfo=ZoneInfo(_ZONE)).timestamp()      # a Friday
    noon = dt.datetime(2027, 1, 1, 12, 0, tzinfo=ZoneInfo(_ZONE)).timestamp()
    assert _why_rules("two", late) == ["cases[1]", "any_of", "state_machine:busy", "timetable:windows[1]"]
    assert _why_rules("zero", noon) == ["otherwise", "any_of", "state_machine:idle", "timetable:otherwise"]


# ---------------------------------------------------------------------------------------------------------------------
# a bare rule has a name
# ---------------------------------------------------------------------------------------------------------------------

_MACHINE_SPEC = {"first_phase": "idle", "phases": {"idle": {}, "busy": {}},
                 "moves": [{"exit": "idle", "enter": "busy", "if": {"house/a": "== on"}}]}


def test_a_bare_rule_evaluated_without_a_name_is_refused():
    kind = need("StateMachine")
    named = kind.from_spec(_MACHINE_SPEC, name="house/m")
    assert last_values(named.evaluate(at(0.0, house__a="on"), 0.0)).get("house/m") == "busy"
    nameless = kind.from_spec(_MACHINE_SPEC)
    error = refusal(lambda: nameless.evaluate(at(0.0, house__a="on"), 0.0))
    assert error.key == "name", error.key
