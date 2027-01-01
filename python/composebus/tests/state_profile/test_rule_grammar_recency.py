"""Acceptance tests for the recency rules (seen_within) and the schedule (SPEC:BUS-RULE-GRAMMAR revision 2.16).

Scenarios SCEN-SPE-SEEN-WITHIN-BROKER-AGE, -RESTART-CARRIED-OVER and -BOX-OFF-FOR-HOURS, and the schedule scenarios
SCEN-SPE-SCHEDULE-WINDOW-AND-SEASON-WRAP and -WITH-PREDICATE (the rule kind is written timetable). The call shapes are
those listed in _api.py: the host passes first_wait={name: bool} and watching=bool per call, and now is
POSIX epoch seconds, which a timetable reads in the profile's timezone. The tests after the
scenarios reach behaviour of the library that no scenario does.

A watched history is stepped every 10 minutes (watch()), because a span over 15 minutes is unwatched. The
scenario samples sit a minute or more off every window edge; the edges themselves have their own test.
"""

import datetime as dt
import sys
from pathlib import Path

from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _api import (  # noqa: E402
    HOUR,
    WELLBEING_YAML,
    door_retained_unknown_age,
    last_values,
    live,
    motion_live,
    motion_silent_retained_old,
    need,
    profile_from_yaml,
    retained,
    watch,
)

NAMES = ("house/motion", "house/door/activity")
WELLBEING_FACTS = ("house/wellbeing", "house/seen_8h", "house/seen_24h")


def track(state, changes):
    """Accumulate the last published value per name, as a host reading the facts would."""
    state.update(last_values(changes))
    return state


def first_wait(on):
    return {name: on for name in NAMES}


# ---------------------------------------------------------------------------------------------------------------------
# REQ-SPE-SEEN-WITHIN-BROKER-AGE (the scenario: a restart with retained values, then nothing arriving, or live motion)
# ---------------------------------------------------------------------------------------------------------------------

def test_scen_spe_seen_within_broker_age():
    held = {**door_retained_unknown_age(), **motion_silent_retained_old()}
    # after its first wait the door value is judged from its arrival (fresh), and seen_within still ignores it
    held_after_wait = {**held, **door_retained_unknown_age(verdict="fresh")}

    # run 1: live motion arrives during the first wait; the door is not yet judged, the 25-hour-old motion is outside
    p = profile_from_yaml(WELLBEING_YAML)
    state = track({}, p.evaluate(held, 0.0, first_wait=first_wait(True), watching=True))
    assert state["house/wellbeing"] == "unknown"
    assert state["house/seen_8h"] == "unknown"
    state = track(state, p.evaluate({**held, **motion_live(60.0)}, 60.0, first_wait=first_wait(True), watching=True))
    assert state["house/wellbeing"] == "ok", "a live arrival in the set reads true, so the fact reads ok"
    assert state["house/seen_8h"] == "yes"

    # run 2: nothing arrives; the first waits pass (end at 600 s); the box watches for 25 hours
    p = profile_from_yaml(WELLBEING_YAML)
    state = track({}, p.evaluate(held, 0.0, first_wait=first_wait(True), watching=True))
    state = track(state, p.evaluate(held_after_wait, 600.0, first_wait=first_wait(False), watching=True))
    seen_ok = False
    before = 600.0
    for k in range(1, 26):
        now = k * HOUR + 60.0
        seen = watch(p, state, held_after_wait, (before, now), first_wait=first_wait(False))
        before = now
        seen_ok = seen_ok or any(s.get("house/wellbeing") == "ok" for s in seen)
        if k < 8:
            assert state.get("house/seen_8h") == "unknown", (k, state)
        if k == 8:
            assert state["house/seen_8h"] == "no", "the 8 h set is false at 8 h (the door is ignored)"
            assert state["house/wellbeing"] == "unknown", "the 24 h window is not yet watched in full"
        if k == 24:
            assert state["house/seen_24h"] == "no", "the 24 h set is false at 24 h"
            assert state["house/wellbeing"] == "concern", "both windows watched in full: the default concern"
    assert not seen_ok, "the fact must never read ok in this run"


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-SEEN-WITHIN-RESTART-CARRIED-OVER (a one-minute stop changes nothing)
# ---------------------------------------------------------------------------------------------------------------------

def test_scen_spe_seen_within_restart_carried_over():
    t0 = 0.0
    p = profile_from_yaml(WELLBEING_YAML)
    motion = motion_live(t0)                                  # one message, held by the host until the stop
    state = track({}, p.evaluate(motion, t0, first_wait=first_wait(False), watching=True))
    assert state["house/wellbeing"] == "ok"
    watch(p, state, motion, (t0, HOUR), first_wait=first_wait(False))
    saved = p.save_state()                                   # the engine stops at T0 + 1 h ...

    q = profile_from_yaml(WELLBEING_YAML)                    # ... and restarts a minute later
    q.restore_state(saved)
    retained_no_age = {"house/motion": retained("on", HOUR + 60.0, None, verdict="stale")}
    # only changes are returned, so the values published before the stop are carried on
    changes = q.evaluate(retained_no_age, HOUR + 60.0, first_wait=first_wait(False), watching=True)
    republished = set(WELLBEING_FACTS) & {c.name for c in changes}
    assert not republished, f"unchanged facts were returned after the restore: {republished}"
    state = track(state, changes)
    assert state["house/wellbeing"] == "ok", "the one-minute gap is within the tolerance: no change"
    assert state["house/seen_8h"] == "yes"

    samples = []
    before = HOUR + 60.0
    for h in [1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 8.5, 12.5, 20.5, 23.5, 24.5, 25.5]:
        watch(q, state, retained_no_age, (before, h * HOUR), first_wait=first_wait(False))
        before = h * HOUR
        samples.append((h, state.get("house/wellbeing")))
    for h, value in samples:
        if h < 8:
            assert value == "ok", (h, value)
        elif h < 24:
            assert value == "check-in", (h, value)
        else:
            assert value == "concern", (h, value)
    assert "unknown" not in [v for _, v in samples], "no read of unknown arises from the restart"


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-SEEN-WITHIN-BOX-OFF-FOR-HOURS (a gap of 20 h, longer than the tolerance)
# ---------------------------------------------------------------------------------------------------------------------

def test_scen_spe_seen_within_box_off_for_hours():
    # run 1: nothing arrives after the restart at T0 + 21 h
    p = profile_from_yaml(WELLBEING_YAML)
    motion = motion_live(0.0)
    state = track({}, p.evaluate(motion, 0.0, first_wait=first_wait(False), watching=True))
    watch(p, state, motion, (0.0, HOUR), first_wait=first_wait(False))
    saved = p.save_state()                                   # stopped at T0 + 1 h
    q = profile_from_yaml(WELLBEING_YAML)
    q.restore_state(saved)
    # only changes are returned, so the values published before the stop are carried on
    state = track(state, q.evaluate({}, 21 * HOUR, first_wait=first_wait(False), watching=True))  # restart
    readings = {}
    before = 21 * HOUR
    for label, now in [("21h+1m", 21 * HOUR + 60), ("28h", 28 * HOUR), ("29h+1m", 29 * HOUR + 60),
                       ("44h", 44 * HOUR), ("45h+1m", 45 * HOUR + 60)]:
        watch(q, state, {}, (before, now), first_wait=first_wait(False))
        before = now
        readings[label] = dict(state)
    assert readings["21h+1m"]["house/wellbeing"] == "unknown", "unknown, never concern, while the 8 h window is unwatched"
    assert readings["28h"]["house/wellbeing"] == "unknown"
    assert readings["29h+1m"]["house/seen_8h"] == "no", "the 8 h window is watched in full from T0 + 29 h"
    assert readings["29h+1m"]["house/wellbeing"] == "unknown", "the 24 h window still holds the unwatched hours"
    assert readings["44h"]["house/wellbeing"] == "unknown"
    assert readings["45h+1m"]["house/seen_24h"] == "no"
    assert readings["45h+1m"]["house/wellbeing"] == "concern", "concern only once the 24 h window is watched in full"

    # run 2: live motion at T0 + 22 h: both sets read true at once and the fact reads ok
    p = profile_from_yaml(WELLBEING_YAML)
    state = track({}, p.evaluate(motion, 0.0, first_wait=first_wait(False), watching=True))
    watch(p, state, motion, (0.0, HOUR), first_wait=first_wait(False))
    q = profile_from_yaml(WELLBEING_YAML)
    q.restore_state(p.save_state())
    track(state, q.evaluate({}, 21 * HOUR, first_wait=first_wait(False), watching=True))
    assert state["house/wellbeing"] == "unknown", "the restart at T0 + 21 h reads unknown before any arrival"
    watch(q, state, {}, (21 * HOUR, 22 * HOUR - 600), first_wait=first_wait(False))
    state = track(state, q.evaluate(motion_live(22.0 * HOUR), 22 * HOUR, first_wait=first_wait(False), watching=True))
    assert state["house/seen_8h"] == "yes" and state["house/seen_24h"] == "yes"
    assert state["house/wellbeing"] == "ok"


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-SCHEDULE-WINDOW-AND-SEASON-WRAP (IF-SPE-MODES-AND-SCHEDULE; a window across midnight, a season across the year)
# ---------------------------------------------------------------------------------------------------------------------

# A zone away from UTC, so that a timetable that ignores the profile's timezone gives a wrong answer.
_ZONE = "America/New_York"


def _local(*when):
    """A local wall time in _ZONE as the clock's float epoch seconds."""
    return dt.datetime(*when, tzinfo=ZoneInfo(_ZONE)).timestamp()


_SCHEDULE_YAML = """
state_profile:
  id: schedule
  version: 1
  timezone: America/New_York
  modes:
    house/window/night:
      timetable:
        windows:
          - {days: [fri], opens: "22:00", closes: "06:30", then: inside}
        otherwise: outside
    house/season/winter:
      timetable:
        windows:
          - {days: [mon, tue, wed, thu, fri, sat, sun], opens: "00:00", closes: "23:59",
             season: {opens: "11-01", closes: "03-31"}, then: winter}
        otherwise: summer
"""


def test_scen_spe_schedule_window_and_season_wrap():
    assert dt.datetime(2027, 1, 2).weekday() == 5 and dt.datetime(2027, 1, 1).weekday() == 4  # Fri 1 Jan, Sat 2 Jan
    probes = [
        (_local(2027, 1, 2, 5, 0), "house/window/night", "inside"),      # Saturday 05:00: the Friday's window
        (_local(2027, 1, 2, 23, 0), "house/window/night", "outside"),    # Saturday 23:00: outside
        (_local(2027, 1, 15, 12, 0), "house/season/winter", "winter"),   # 15 January: inside the season
        (_local(2027, 6, 1, 12, 0), "house/season/winter", "summer"),    # 1 June: outside
    ]
    for when, name, expected in probes:
        profile = profile_from_yaml(_SCHEDULE_YAML)               # a fresh profile: its first evaluation publishes
        values = last_values(profile.evaluate({}, when))
        assert values.get(name) == expected, (when, name, values)


# ---------------------------------------------------------------------------------------------------------------------
# SCEN-SPE-SCHEDULE-WITH-PREDICATE (IF-SPE-RULE-CASES over a timetable fact and another input)
# ---------------------------------------------------------------------------------------------------------------------

_ASLEEP_HEAT_YAML = """
state_profile:
  id: asleep-heat
  version: 1
  timezone: America/New_York
  modes:
    house/mode/asleep:
      timetable:
        windows:
          - {days: [fri], opens: "22:00", closes: "06:30", then: asleep}
        otherwise: awake
  derive:
    house/heat/plan:
      cases:
        - if: {house/mode/asleep: "== asleep", heat/on: "== on"}
          then: closed
      otherwise: open
"""


def test_scen_spe_schedule_with_predicate():
    inside = _local(2027, 1, 2, 5, 0)          # asleep (the timetable's window)
    outside = _local(2027, 1, 2, 12, 0)        # awake
    for when, heat, expected in [(inside, "on", "closed"), (inside, "off", "open"),
                                 (outside, "on", "open"), (outside, "off", "open")]:
        profile = profile_from_yaml(_ASLEEP_HEAT_YAML)
        values = last_values(profile.evaluate({"heat/on": live(heat, when)}, when))
        assert values.get("house/heat/plan") == expected, (when, heat, values)


# ---------------------------------------------------------------------------------------------------------------------
# Behaviour with no scenario of its own
# ---------------------------------------------------------------------------------------------------------------------

_SEEN_1H_YAML = """
state_profile:
  id: seen-1h
  version: 1
  derive:
    house/seen_1h:
      cases:
        - if: {house/motion: {seen_within: 1h}}
          then: "yes"
      otherwise: "no"
"""

_SEEN = "house/seen_1h"


def _watched_to_1800():
    """A profile that never heard motion, watched from 0 to 1800 s, and what it last published."""
    profile = profile_from_yaml(_SEEN_1H_YAML)
    state = track({}, profile.evaluate({}, 0.0))
    watch(profile, state, {}, (0.0, 1800.0))
    assert state[_SEEN] == "unknown", state
    return profile, state


def _reads_no_from(profile, state, start, at):
    """unknown up to one second before `at`, "no" at `at`: the window is watched in full from then."""
    watch(profile, state, {}, (start, at - 1))
    assert state[_SEEN] == "unknown", (at - 1, state)
    state = track(state, profile.evaluate({}, at))
    assert state[_SEEN] == "no", (at, state)


def test_a_span_longer_than_15_minutes_is_unwatched_on_one_live_object():
    profile = profile_from_yaml(_SEEN_1H_YAML)                 # spans of exactly 15 min are watched
    state = track({}, profile.evaluate({}, 0.0))
    watch(profile, state, {}, (0.0, 3600.0), step=900)
    assert state[_SEEN] == "no", state

    profile = profile_from_yaml(_SEEN_1H_YAML)                 # spans of 15 min + 1 s are not
    state = track({}, profile.evaluate({}, 0.0))
    watch(profile, state, {}, (0.0, 901.0 * 6), step=901)
    assert state[_SEEN] == "unknown", state

    profile, state = _watched_to_1800()                        # one long span: watched again from its end
    state = track(state, profile.evaluate({}, 2701.0))
    _reads_no_from(profile, state, 2701.0, 2701.0 + 3600)

    profile, state = _watched_to_1800()                        # watching=False on the call that ends a span
    state = track(state, profile.evaluate({}, 2400.0, watching=False))
    _reads_no_from(profile, state, 2400.0, 2400.0 + 3600)


def test_the_span_across_a_restore_follows_the_same_rule():
    for first_call, full_at in [(2700.0, 3600.0), (2701.0, 2701.0 + 3600)]:
        profile, state = _watched_to_1800()
        restored = profile_from_yaml(_SEEN_1H_YAML)
        restored.restore_state(profile.save_state())
        state = track(state, restored.evaluate({}, first_call))
        _reads_no_from(restored, state, first_call, full_at)


def test_a_counted_time_exactly_w_before_now_is_outside():
    motion = motion_live(0.0)
    profile = profile_from_yaml(_SEEN_1H_YAML)
    state = track({}, profile.evaluate(motion, 0.0))
    watch(profile, state, motion, (0.0, 3599.0))
    assert state[_SEEN] == "yes", state
    state = track(state, profile.evaluate(motion, 3600.0))
    assert state[_SEEN] == "no", state


def test_a_window_includes_opens_and_excludes_closes():
    for when, expected in [(_local(2027, 1, 1, 21, 59, 59), "outside"), (_local(2027, 1, 1, 22, 0), "inside"),
                           (_local(2027, 1, 2, 6, 29, 59), "inside"), (_local(2027, 1, 2, 6, 30), "outside")]:
        values = last_values(profile_from_yaml(_SCHEDULE_YAML).evaluate({}, when))
        assert values.get("house/window/night") == expected, (when, values)


def test_a_season_includes_the_whole_of_its_last_and_first_day():
    for when, expected in [(_local(2027, 3, 31, 0, 0), "winter"), (_local(2027, 3, 31, 23, 58, 59), "winter"),
                           (_local(2027, 4, 1, 0, 0), "summer"), (_local(2027, 10, 31, 23, 58, 59), "summer"),
                           (_local(2027, 11, 1, 0, 0), "winter")]:
        values = last_values(profile_from_yaml(_SCHEDULE_YAML).evaluate({}, when))
        assert values.get("house/season/winter") == expected, (when, values)


def test_a_schedule_without_a_timezone_is_refused():
    profile_error = need("ProfileError")
    profile_from_yaml(_SCHEDULE_YAML)                          # control: with the zone it loads
    without = _SCHEDULE_YAML.replace("  timezone: America/New_York\n", "")
    assert without != _SCHEDULE_YAML
    with_error = None
    try:
        profile_from_yaml(without)
    except profile_error as exc:
        with_error = exc
    assert with_error is not None, "a schedule with no timezone was accepted"
    assert with_error.key == "state_profile.timezone", with_error.key


_DST_YAML = """
state_profile:
  id: dst
  version: 1
  timezone: America/New_York
  modes:
    house/gap:
      timetable:
        windows:
          - {days: [sun], opens: "02:30", closes: "04:00", then: inside}
        otherwise: outside
    house/early:
      timetable:
        windows:
          - {days: [sun], opens: "00:30", closes: "01:30", then: inside}
        otherwise: outside
    house/late:
      timetable:
        windows:
          - {days: [sun], opens: "01:30", closes: "03:00", then: inside}
        otherwise: outside
"""


def _modes_at(when):
    return last_values(profile_from_yaml(_DST_YAML).evaluate({}, when))


def test_a_window_starting_in_the_skipped_hour_starts_at_the_first_existing_instant():
    before = _local(2027, 3, 14, 1, 59, 59)                    # Sunday; 02:00 to 03:00 does not exist
    after = _local(2027, 3, 14, 3, 0)
    assert dt.datetime(2027, 3, 14).weekday() == 6 and after - before == 1
    assert _modes_at(before).get("house/gap") == "outside"
    assert _modes_at(after).get("house/gap") == "inside"
    assert _modes_at(_local(2027, 3, 14, 4, 0)).get("house/gap") == "outside"


def test_a_repeated_local_time_is_read_at_its_first_occurrence():
    first = _local(2027, 11, 7, 1, 15)                         # Sunday; 01:00 to 02:00 happens twice
    second = dt.datetime(2027, 11, 7, 1, 15, fold=1, tzinfo=ZoneInfo(_ZONE)).timestamp()
    assert dt.datetime(2027, 11, 7).weekday() == 6 and second - first == HOUR
    for when, early, late in [(first, "inside", "outside"), (second, "outside", "inside")]:
        values = _modes_at(when)
        assert (values.get("house/early"), values.get("house/late")) == (early, late), (when, values)


_UNTRUSTED_YAML = """
state_profile:
  id: untrusted
  version: 1
  timezone: America/New_York
  modes:
    house/mode/night:
      timetable:
        windows:
          - {days: [fri], opens: "22:00", closes: "06:30", then: inside}
        otherwise: outside
      on_unknown: held
    house/mode/bare:
      timetable:
        windows:
          - {days: [fri], opens: "22:00", closes: "06:30", then: inside}
        otherwise: outside
"""


def test_an_untrusted_clock_makes_every_schedule_unknown():
    inside = _local(2027, 1, 2, 5, 0)
    profile = profile_from_yaml(_UNTRUSTED_YAML)
    values = last_values(profile.evaluate({}, inside, time_trusted=False))
    assert (values.get("house/mode/night"), values.get("house/mode/bare")) == ("held", "unknown"), values
    values.update(last_values(profile.evaluate({}, inside + 1, time_trusted=True)))
    assert (values["house/mode/night"], values["house/mode/bare"]) == ("inside", "inside"), values
