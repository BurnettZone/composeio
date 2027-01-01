"""composebus.rules: the state-profile rule library (SPEC:BUS-RULE-GRAMMAR, revision 2.19).

A profile writes facts as rules instead of a program, and a Python bus app uses the same classes as a library with
no bus and no engine (DEC-SPE-ONE-GRAMMAR-TWO-WAYS-IN, REQ-SPE-LIBRARY-STANDALONE-EVALUATE)::

    profile = Profile.from_yaml(text)                    # or Profile(id=, version=, derive=[Fact(...)], ...)
    changes = profile.evaluate(inputs, now, first_wait={...}, watching=True, time_trusted=True)
    state = profile.save_state()                         # JSON data; restore_state(state) on a new Profile, which may
                                                         # be another version of the same id: unchanged facts carry on

An input is {"value", "verdict": fresh|stale|expired|not_yet_judged, "arrived_at", "broker_age", "retained"}; a
name never published is absent. `now` is float POSIX seconds on the caller's clock: nothing here reads a clock.
evaluate() returns only changes, as Change(name, value, kind, scope) with kind
"state" or "event" and scope "default" or "local". Profile.from_yaml needs the
optional extra composebus[rules] (PyYAML); the rest needs no extra. A refusal is
ProfileError(key, line, cycle). One class per rule kind: Cases, AllOf, AnyOf, NoneOf, WorstOf, CountOf,
StateMachine (the latch and the ladder are short forms of it), HeldFor, CountWithin, Timetable; with Fact, Emit,
Override and Profile. Every rule has from_spec(mapping, *, name=None), instance(key) and, with a name, evaluate().
"""

from ._base import Change, ProfileError
from ._kinds import Cases, CountWithin
from ._logic import AllOf, AnyOf, CountOf, HeldFor, NoneOf, Rule, WorstOf
from ._machine import StateMachine
from ._profile import Emit, Fact, Override, Profile
from ._timetable import Timetable

__all__ = [
    "AllOf", "AnyOf", "Cases", "Change", "CountOf", "CountWithin", "Emit", "Fact", "HeldFor", "NoneOf", "Override",
    "Profile", "ProfileError", "Rule", "StateMachine", "Timetable", "WorstOf",
]
