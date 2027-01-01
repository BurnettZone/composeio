"""Shared helpers and fixtures for the state-profile rule grammar acceptance tests (SPEC:BUS-RULE-GRAMMAR).

Nothing in this file is the library. Every call into composebus.rules goes through rules() or need(), which raise
ImportError until the module and the named class or function exist. An unbuilt library therefore fails each test
as "not built" (ImportError), and the xfail markers accept only ImportError and AssertionError, so a typo in a test
(NameError, TypeError, AttributeError on a test's own object) is reported as a real failure, not as an expected one.

CALL SHAPES (with the key names of spec revision 2.16):
  - Profile.from_yaml(text) -> Profile; profile.save_state() -> a JSON-serializable dict carrying the profile id and
    version, and restore_state(state), which refuses another id or version with ProfileError.
  - an input is {"value", "verdict": fresh|stale|expired|not_yet_judged, "arrived_at": float, "broker_age": float|None,
    "retained": bool}. The same arrived_at is the same message. A name never published is absent from inputs.
  - evaluate(inputs, now, *, first_wait=None, watching=True) -> a list of Change(name, value, kind), kind "state" or
    "event"; only changes are returned.
  - now is float seconds, read as POSIX epoch seconds; a timetable converts it through the profile's timezone key.
  - the library takes no namespace registry.
  - rule.instance(key) on every rule; from_spec(mapping, *, name=None) is the direct construction.
  - a refused document raises ProfileError(ValueError) with the attributes key, line and cycle; key is the dotted
    path from the document root with list positions in brackets and cycle repeats its first name at the end,
    starting at the smallest name and following reads edges.
  - constructors are keyword-only and mirror the YAML; a bare rule takes name= and names its Changes by it, an instance
    is <name>/<key>. StateMachine(name=, first_phase=, phases=, moves=), Emit(namespace=, value=,
    on={<name>: {becomes: v}}, once_per=), Profile(id=, version=, derive=, emits=).
  - an emit's Change has the emit's namespace as name and its payload as value, kind "event".
  - the first evaluate() returns every fact's value and _why; a restored profile returns nothing unchanged.
  - a span between two evaluate() calls is watched iff the call that ends it says watching=True and the span is at most
    15 minutes: a test that needs a watched history steps the clock (watch()).
  - timetables are entries of state_profile.modes; time_trusted: bool = True is a keyword of evaluate.
"""

import importlib
import re
import textwrap
from dataclasses import dataclass

import yaml

MODULE = "composebus.rules"


def rules():
    try:
        return importlib.import_module(MODULE)
    except ModuleNotFoundError as exc:
        raise ImportError(f"{MODULE} is not built yet (CMP-SPE-RULE-EVALUATORS)") from exc


def need(name):
    try:
        return getattr(rules(), name)
    except AttributeError as exc:
        raise ImportError(f"{MODULE}.{name} is not built yet (IF- node of SPEC:BUS-RULE-GRAMMAR)") from exc


def profile_from_yaml(text):
    return need("Profile").from_yaml(textwrap.dedent(text))


class CoreLoader(yaml.SafeLoader):
    """YAML 1.2 core booleans: on, off, yes and no stay strings; only true and false are booleans."""


CoreLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in found if tag != "tag:yaml.org,2002:bool"]
    for first, found in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
CoreLoader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
                                 list("tTfF"))


def load_yaml(text):
    return yaml.load(textwrap.dedent(text), Loader=CoreLoader)


def line_of(text, fragment):
    """The 1-based line of the one line holding `fragment`, in the text profile_from_yaml gives the loader."""
    found = [i for i, line in enumerate(textwrap.dedent(text).split("\n"), 1) if fragment in line]
    assert len(found) == 1, (fragment, found)
    return found[0]


def refusal(loader):
    """The ProfileError of a refused document. Any other exception is a real failure and passes through."""
    profile_error = need("ProfileError")
    try:
        loader()
    except profile_error as exc:
        assert isinstance(exc, ValueError)
        return exc
    raise AssertionError("the document was accepted; it must be refused as a whole")


def live(value, at, verdict="fresh"):
    """A live message the host received at `at`; passed again on a later tick it keeps its `at`."""
    return {"value": value, "verdict": verdict, "arrived_at": float(at), "broker_age": None, "retained": False}


def retained(value, at, broker_age, verdict="fresh"):
    """A retained message received at `at`, with the age the broker carried (None when it carried none)."""
    return {"value": value, "verdict": verdict, "arrived_at": float(at), "broker_age": broker_age, "retained": True}


def norm(changes):
    """The changes of one evaluate() call as an ordered list of (name, value) pairs."""
    return [(c.name, c.value) for c in changes]


def typed(changes):
    """The same with the lane: (name, value, kind)."""
    return [(c.name, c.value, c.kind) for c in changes]


def last_values(changes):
    return dict(norm(changes))


def run_changes(profile, trace, **host):
    """Replay a recorded trace [(now, inputs), ...]; return every Change in order."""
    out = []
    for now, inputs in trace:
        out.extend(profile.evaluate(inputs, now, **host))
    return out


def run_trace(profile, trace, **host):
    """run_changes as (name, value) pairs."""
    return norm(run_changes(profile, trace, **host))


def watch(profile, state, inputs, span, step=600, **host):
    """Evaluate every `step` s after `start` up to and including `end`, where `span` is (start, end);
    update `state` and return every state seen.

    `step` stays under the 15-minute tolerance, so every span is watched.
    """
    seen = []
    now, end = span
    while now < end:
        now = min(now + step, end)
        state.update(last_values(profile.evaluate(inputs, now, **host)))
        seen.append(dict(state))
    return seen


def current(pairs, name):
    """The value a name reads after a run: its last published value, or None if it was never published."""
    value = None
    for n, v in pairs:
        if n == name:
            value = v
    return value


# ---------------------------------------------------------------------------------------------------------------
# House alarm (worked example 6, SCEN-SPE-EXAMPLE-HOUSE-ALARM; IF-SPE-RULE-STATE-MACHINE, IF-SPE-EMITS)
# ---------------------------------------------------------------------------------------------------------------

HOUSE_ALARM_YAML = """
state_profile:
  id: house-alarm
  version: 1
  description: "A house alarm as a state machine: disarmed, arming, armed, entry delay, triggered"
  derive:
    house/alarm/state:
      state_machine:
        first_phase: disarmed
        phases: {disarmed: {}, arming: {}, armed: {}, entry_delay: {}, triggered: {}}
        moves:
          - {exit: disarmed, enter: arming, if: {house/alarm/arm_request: "== true"}}
          - {exit: arming, enter: disarmed, if: {house/alarm/arm_request: "== false"}}
          - {exit: arming, enter: armed, after: 30s}
          - {exit: armed, enter: disarmed, if: {house/alarm/arm_request: "== false"}}
          - {exit: armed, enter: entry_delay, if: {house/entry_door/state: "== open"}}
          - {exit: armed, enter: triggered, if: {house/window/state: "== open"}}
          - {exit: entry_delay, enter: disarmed, if: {house/alarm/arm_request: "== false"}}
          - {exit: entry_delay, enter: triggered, after: 30s}
          - {exit: triggered, enter: disarmed, if: {house/alarm/arm_request: "== false"}}
  emits:
    - {namespace: house/alarm/siren, value: {state: {namespace: house/alarm/state, default: disarmed}, sound: pulse}, on: {house/alarm/state: {becomes: triggered}}, once_per: 10m}
"""


@dataclass(frozen=True)
class Arrived:
    """When the message behind each house alarm input arrived."""

    arm: float = 0.0
    door: float = 0.0
    window: float = 0.0


def alarm_inputs(arm, door, window="closed", *, at=Arrived()):
    return {
        "house/alarm/arm_request": live("true" if arm else "false", at.arm),
        "house/entry_door/state": live(door, at.door),
        "house/window/state": live(window, at.window),
    }


# (now, inputs): arm at 0, armed after 30 s, entry door opens at 40 (entry delay), triggered at 70 (siren),
# disarmed at 100; a second cycle arms at 110 and triggers at 180, inside the 10-minute siren limit.
# Each input carries the time its message arrived, so a value repeated on a later tick is the same message.
HOUSE_ALARM_TRACE = [
    (0.0, alarm_inputs(True, "closed")),
    (30.0, alarm_inputs(True, "closed")),
    (40.0, alarm_inputs(True, "open", at=Arrived(door=40))),
    (70.0, alarm_inputs(True, "open", at=Arrived(door=40))),
    (100.0, alarm_inputs(False, "closed", at=Arrived(arm=100, door=100))),
    (110.0, alarm_inputs(True, "closed", at=Arrived(arm=110, door=100))),
    (140.0, alarm_inputs(True, "closed", at=Arrived(arm=110, door=100))),
    (150.0, alarm_inputs(True, "open", at=Arrived(arm=110, door=150))),
    (180.0, alarm_inputs(True, "open", at=Arrived(arm=110, door=150))),
]

# (now, state, since) that house/alarm/state must read after each step of HOUSE_ALARM_TRACE
HOUSE_ALARM_STEPS = [
    (0, "arming", 0),
    (30, "armed", 30),
    (40, "entry_delay", 40),
    (70, "triggered", 70),
    (100, "disarmed", 100),
    (110, "arming", 110),
    (140, "armed", 140),
    (150, "entry_delay", 150),
    (180, "triggered", 180),
]


# ---------------------------------------------------------------------------------------------------------------
# Recency (SPEC:BUS-RULE-GRAMMAR REQ-SPE-SEEN-WITHIN-BROKER-AGE): the wellbeing fact and its two windows
# ---------------------------------------------------------------------------------------------------------------

WELLBEING_YAML = """
state_profile:
  id: wellbeing
  version: 1
  derive:
    house/wellbeing:
      cases:
        - if: {any_of: [{house/motion: {seen_within: 8h}}, {house/door/activity: {seen_within: 8h}}]}
          then: ok
        - if: {any_of: [{house/motion: {seen_within: 24h}}, {house/door/activity: {seen_within: 24h}}]}
          then: check-in
      otherwise: concern
      on_unknown: unknown
    house/seen_8h:
      cases:
        - if: {any_of: [{house/motion: {seen_within: 8h}}, {house/door/activity: {seen_within: 8h}}]}
          then: "yes"
      otherwise: "no"
    house/seen_24h:
      cases:
        - if: {any_of: [{house/motion: {seen_within: 24h}}, {house/door/activity: {seen_within: 24h}}]}
          then: "yes"
      otherwise: "no"
"""

HOUR = 3600


def motion_live(at):
    return {"house/motion": live("on", at)}


def motion_silent_retained_old(at=0.0):
    """A retained motion value 25 hours old at its arrival, of known broker age (its verdict is stale)."""
    return {"house/motion": retained("on", at, 25.0 * HOUR, verdict="stale")}


def door_retained_unknown_age(at=0.0, verdict="not_yet_judged"):
    """A retained door-activity value whose broker age is unknown (a 3.1.1 retained message)."""
    return {"house/door/activity": retained("open", at, None, verdict=verdict)}


def wellbeing_sample(profile, now, inputs, first_wait, watching=True):
    return last_values(profile.evaluate(inputs, now, first_wait=first_wait, watching=watching))
