"""The Watchdog of ``compose_plugins.peers``: outages, their numbers and their notice
([PEER-R-WATCH], [PEER-VERDICT])."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta

import pytest

from peers_helpers import T0, Rig, frame, is_int, is_number, is_utc, item, peers, sent_problems, utc

OPS = "notice/agent-ops/watch"
CONDITIONS = ("live", "unreadable", "silent", "stopped", "not-heard-yet")


def watch(**settings) -> Rig:
    return Rig(base="Watchdog", **{"expects": ("mail",), "tell": ("agent-ops",), **settings})


def verdict_problems(name: str, value: dict) -> list:
    rules = {
        "v": lambda v: is_int(v) and v == 1,
        "period_s": lambda v: is_number(v) and v > 0,
        "as_of": is_utc,
        "since": is_utc,
        "watchdog": lambda v: v == "watch",
        "emitter": lambda v: name == f"watch/{v}",
        "condition": lambda v: v in CONDITIONS,
        "outage": lambda v: isinstance(v, bool),
        "episode": lambda v: is_int(v) and v >= 0,
    }
    return [field for field, right in rules.items()
            if field not in value or not right(value[field])]


def verdicts(rig: Rig, emitter: str = "mail") -> list:
    """Every verdict about *emitter* so far; each must be right."""
    found = [one.value for one in rig.heard if one.name == f"watch/{emitter}"]
    assert [verdict_problems(f"watch/{emitter}", one) for one in found] == [[]] * len(found)
    return found


def outages(rig: Rig) -> list:
    """The numbers of all outages said so far, each once, in their order."""
    return list(dict.fromkeys(one["episode"] for one in verdicts(rig) if one["outage"]))


def notices(rig: Rig, name: str = OPS) -> list:
    found = [one for one in rig.heard if one.name == name]
    assert [sent_problems(name, one.value) for one in found] == [[]] * len(found)
    return [one.value for one in found]


def now(rig: Rig) -> tuple:
    """The last verdict's ``condition`` and ``outage``, and the ids of the open items."""
    last = verdicts(rig)[-1]
    return last["condition"], last["outage"], [one["id"] for one in notices(rig)[-1]["items"]]


def speak(rig: Rig, seconds: int = 4, **fields) -> None:
    """One frame of ``mail``, and time enough for the Watchdog to say what follows."""
    rig.send(**{"period_s": 10, **fields})
    rig.walk(seconds)


def number(moment) -> int:
    return int(moment.timestamp())


def silent(rig: Rig) -> int:
    """Let ``mail`` speak once and go silent; gives the number that this outage must have."""
    rig.send(period_s=10)
    rig.step()
    begins = rig.clock.wall + timedelta(seconds=30)
    rig.walk(29)
    assert now(rig) == ("live", False, [])
    rig.walk(5)
    return number(begins)


def test_outage_the_verdict_repeats_every_period():
    rig = watch(expects=("mail", "disk"))
    speak(rig, 40, period_s=60)
    for emitter, state in (("mail", "live"), ("disk", "not-heard-yet")):
        found = verdicts(rig, emitter)
        assert 12 <= len(found) <= 15
        assert {one["period_s"] for one in found} == {3}
        assert (found[-1]["condition"], found[-1]["outage"], found[-1]["episode"]) == (
            state, False, 0)
        times = [T0] + [datetime.fromisoformat(one["as_of"][:-1] + "+00:00") for one in found]
        assert max(b - a for a, b in zip(times, times[1:])) <= timedelta(seconds=3)


def test_outage_of_a_silent_emitter_is_one_number_and_one_item():
    rig = watch()
    rig.walk(40)
    episode = silent(rig)
    for _ in range(3):
        assert now(rig) == ("silent", True, [f"mail:{episode}"])
        rig.walk(100)
    assert outages(rig) == [episode]
    last, since = notices(rig)[-1], verdicts(rig)[-1]["since"]
    assert since == utc(T0 + timedelta(seconds=71))
    assert (last["emitter"], last["total"], last["fragment"]) == ("watch", 1, "mail offline")
    assert (last["items"][0]["when"], last["items"][0]["text"]) == (
        "now", "mail: silent since 18:41Z")
    assert {one["id"] for value in notices(rig) for one in value["items"]} == {f"mail:{episode}"}


def test_outage_ends_with_the_emitter_live_and_its_item_goes():
    rig = watch()
    episode = silent(rig)
    speak(rig)
    assert now(rig) == ("live", False, [])
    assert verdicts(rig)[-1]["episode"] == episode
    assert (notices(rig)[-1]["status"], notices(rig)[-1]["total"]) == ("ok", 0)


def test_outage_stays_one_while_the_state_changes_and_is_not_live():
    rig = watch()
    episode = silent(rig)
    for status, state in (("unreadable", "unreadable"), ("stopping", "stopped")):
        speak(rig, status=status)
        assert now(rig) == (state, True, [f"mail:{episode}"])
    rig.walk(400)
    assert outages(rig) == [episode]


def test_outage_the_next_one_has_a_greater_number():
    rig = watch()
    first = silent(rig)
    speak(rig)
    second = silent(rig)
    assert second > first
    assert outages(rig) == [first, second]
    assert now(rig) == ("silent", True, [f"mail:{second}"])


@pytest.mark.parametrize("restart", [False, True])
def test_outage_the_next_number_is_greater_though_the_clock_was_set_back(restart):
    rig = watch()
    first = silent(rig)
    speak(rig)
    rig.step(1, wall=-7200)
    rig = rig.restarted() if restart else rig
    silent(rig)
    assert outages(rig)[-1] == first + 1
    assert now(rig) == ("silent", True, [f"mail:{first + 1}"])


def test_outage_keeps_its_number_over_a_restart():
    """Before the source speaks, after the time for a first frame, and until it is live."""
    rig = watch()
    episode = silent(rig)
    for _ in range(2):
        rig = rig.restarted()
        rig.walk(4)
        assert now(rig) == ("not-heard-yet", True, [f"mail:{episode}"])
        rig.walk(120)
        assert now(rig) == ("not-heard-yet", True, [f"mail:{episode}"])
        assert outages(rig) == [episode]
    speak(rig)
    assert now(rig) == ("live", False, [])
    assert outages(rig) == [episode]


def test_outage_is_saved_before_it_is_published():
    """A Watchdog that starts from the store as it was at the first verdict, or the first
    notice, knows the number."""
    rig, saved = watch(), {}

    def keep(message):
        value = message.value
        if message.namespace == "watch/mail" and value["outage"]:
            saved.setdefault("verdict", copy.deepcopy(rig.store.load()))
        if message.namespace == OPS and value["items"]:
            saved.setdefault("notice", copy.deepcopy(rig.store.load()))
    rig.bus.on_message(keep)
    episode = silent(rig)
    rig.clock.advance(60)
    assert sorted(saved) == ["notice", "verdict"]
    for data in saved.values():
        store = peers().MemoryStore()
        store.save(data)
        again = rig.restarted(store)
        again.walk(4)
        assert now(again) == ("not-heard-yet", True, [f"mail:{episode}"])


def test_outage_of_a_planned_stop_counts_at_grace_s():
    rig = watch()
    speak(rig)
    rig.send(period_s=10, status="stopping")
    rig.step()
    begins = rig.clock.wall + timedelta(seconds=300)
    rig.walk(299)
    assert now(rig) == ("stopped", False, []) and outages(rig) == []
    rig.walk(5)
    assert now(rig) == ("stopped", True, [f"mail:{number(begins)}"])


def test_outage_of_a_planned_stop_does_not_begin_when_it_comes_back():
    rig = watch()
    speak(rig, status="stopping", seconds=290)
    speak(rig, period_s=200, seconds=290)
    assert now(rig) == ("live", False, []) and outages(rig) == []


def test_outage_of_an_unreadable_source_counts_at_grace_s():
    rig = watch()

    def say():
        rig.send(period_s=10, status="unreadable")
    rig.walk(300, say)
    assert now(rig) == ("unreadable", False, []) and outages(rig) == []
    rig.walk(5, say)
    assert now(rig)[:2] == ("unreadable", True)
    assert outages(rig) == [number(T0 + timedelta(seconds=301))]


def test_outage_of_an_emitter_never_heard_counts_at_first_frame_s():
    rig = watch()
    rig.walk(89)
    assert now(rig) == ("not-heard-yet", False, []) and outages(rig) == []
    rig.walk(5)
    assert now(rig)[:2] == ("not-heard-yet", True)
    assert len(outages(rig)) == 1


def test_outage_waits_on_the_steady_clock():
    rig = watch()
    rig.step(1, wall=7200)
    rig.walk(87)
    assert now(rig) == ("not-heard-yet", False, [])


def test_outage_of_two_emitters_is_two_items_in_one_notice():
    rig = watch(expects=("mail", "disk"))
    rig.walk(95)
    last = notices(rig)[-1]
    assert (last["fragment"], last["total"]) == ("2 emitters offline", 2)
    assert sorted(one["id"].split(":")[0] for one in last["items"]) == ["disk", "mail"]


def test_outage_is_told_to_each_audience_of_tell_and_to_no_other():
    rig = watch(tell=("agent-ops", "operator"))
    rig.walk(95)
    for audience in ("agent-ops", "operator"):
        assert len(notices(rig, f"notice/{audience}/watch")[-1]["items"]) == 1
    assert {one.name for one in rig.heard} == {
        "watch/mail", OPS, "notice/operator/watch"}


def test_outage_the_watchdog_offers_no_digest_and_does_not_watch_itself():
    """It hears the ``now`` items of others and its own notices, and passes none on."""
    rig = watch()
    rig.feed(frame(item("m1"), period_s=10))
    rig.walk(100)
    assert now(rig)[1] is True
    assert rig.offered == []
    assert {one.name for one in rig.heard if one.name.startswith("watch/")} == {"watch/mail"}
