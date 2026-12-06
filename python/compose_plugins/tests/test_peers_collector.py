"""What a Collector of ``compose_plugins.peers`` lets in, holds and judges
([PEER-R-ACCEPT], [PEER-R-WAIT], [PEER-R-KEEP], [PEER-R-CONDITIONS], [PEER-R-GOODBYE])."""
from __future__ import annotations

import dataclasses
import threading
from datetime import datetime, timezone

import pytest
from composebus.bus import ComposeIOBus
from composebus.transport import BusMessage, MessageType

from peers_helpers import (
    BROKEN, T0, Rig, ago, broken, frame, ids, item, peers, sample, told,
)

MAIL = "notice/agent-a/mail"
OLDER = "2026-12-06T16:00:00.000Z-ffffffff"
NEWER = "2026-12-06T18:00:00.000Z-00000000"


# --------------------------------------------------------------------------- #
# test_acceptance
# --------------------------------------------------------------------------- #
class Untouchable:
    """A value that notes every use of it."""

    def __init__(self):
        object.__setattr__(self, "uses", [])

    def __getattribute__(self, name):
        uses = object.__getattribute__(self, "uses")
        if name != "uses":
            uses.append(name)
        return object.__getattribute__(self, name)


def _note(name):
    def used(self, *_):
        self.uses.append(name)
        raise TypeError(f"{name} of a value that was not listed")
    return used


for _name in ("getitem", "contains", "iter", "len", "eq", "bool", "repr", "str", "hash"):
    setattr(Untouchable, f"__{_name}__", _note(_name))


def carry(rig: Rig, name: str, kind: MessageType, value) -> None:
    """Put a ready message on the bus; the bus itself doesn't look at its value."""
    rig.bus.send_message(BusMessage(namespace=name, type=kind, value=value))


def test_acceptance_the_bus_does_not_touch_a_carried_value():
    """The control of the next test: what notes a use is the Collector's, not the bus's."""
    peers()
    value, bus = Untouchable(), ComposeIOBus()
    bus.send_message(BusMessage(namespace="other", type=MessageType.STATE, value=value))
    assert value.uses == []
    assert isinstance(value, dict) is False and value.uses


@pytest.mark.parametrize("name,kind,reason", [
    ("notice/agent-b/mail", MessageType.STATE, "not-listed"),
    (MAIL, MessageType.EVENT, "not-state"),
    (MAIL, MessageType.LOG_ENTRY, "not-state")])
def test_acceptance_a_refused_value_is_not_touched_and_counts_at_once(name, kind, reason):
    rig, value = Rig(accepts=(MAIL,)), Untouchable()
    carry(rig, name, kind, value)
    assert rig.count(reason) == 1
    rig.step()
    assert value.uses == []
    assert (rig.count(reason), rig.count("accepted")) == (1, 0)


def test_acceptance_a_repeat_is_heard_and_counted():
    """The very same frame every period: an exact subscriber of the bus would hear it once."""
    rig, same = Rig(), frame(item("m1"), period_s=10)
    for round_ in range(1, 8):
        rig.feed(same)
        rig.walk(10)
        assert rig.count("accepted") == round_
        assert rig.state() == "live"


def test_acceptance_a_frame_counts_at_the_step_that_takes_it_in():
    rig = Rig()
    rig.send(item("m1"))
    assert rig.count("accepted") == 0 and rig.held() == {}
    rig.step()
    assert rig.count("accepted") == 1 and rig.held() == {"mail": ["m1"]}


def test_acceptance_the_empty_list_lets_nothing_in():
    rig = Rig(accepts=())
    rig.send(item("m1"))
    assert rig.step() == []
    assert (rig.count("not-listed"), rig.count("accepted"), rig.held()) == (1, 0, {})


@pytest.mark.parametrize("entry,taken", [
    (MAIL, True), ("notice/agent-a/*", True), ("notice/*", True), ("*", True),
    ("notice/agent-a/mail/*", False), ("notice/agent/*", False), ("notice/agent-a", False),
    ("notice/agent-a/mai", False), ("notice/agent-b/*", False)])
def test_acceptance_of_a_name_by_an_entry(entry, taken):
    rig = Rig(accepts=(entry,))
    rig.send(item("m1"))
    rig.step()
    assert rig.held() == ({"mail": ["m1"]} if taken else {})
    assert (rig.count("accepted"), rig.count("not-listed")) == ((1, 0) if taken else (0, 1))


def test_acceptance_a_pattern_takes_any_depth_below_and_not_the_name_itself():
    """No frame may stand under these names, so a listed one is a bad frame."""
    rig = Rig(accepts=("a/*",))
    for name, listed in (("a", 0), ("ab", 0), ("a/b", 1), ("a/b/c", 2), ("a/b/c/d", 3)):
        rig.feed(sample(), name)
        rig.step()
        assert rig.count("bad-frame") == listed
    assert rig.count("not-listed") == 2


@pytest.mark.parametrize("entry", ["a/*/b", "a/*/*", "a*", "*/a", "**", "a/b*", "*a"])
def test_acceptance_a_star_elsewhere_is_refused(entry):
    with pytest.raises(ValueError) as refused:
        Rig(accepts=(MAIL, entry))
    assert "accepts" in str(refused.value) and entry in str(refused.value)


def test_acceptance_start_asks_the_transports_for_every_entry():
    api, asked = peers(), []

    class Bus(ComposeIOBus):
        def subscribe_pattern(self, pattern, callback):
            asked.append(pattern)
            return super().subscribe_pattern(pattern, callback)

    class Listener(api.Collector):
        accepts = (MAIL, "notice/agent-b/*")

        def deliver(self, digest):
            return True

    it = Listener(Bus(), store=api.MemoryStore())
    it.start(worker=False)
    it.stop()
    assert sorted(asked) == sorted(Listener.accepts)


@pytest.mark.parametrize("name,value", [("tick_s", 0), ("tick_s", -1), ("ticket_s", -1)])
def test_settings_a_wrong_one_is_refused_with_its_name_and_value(name, value):
    with pytest.raises(ValueError) as refused:
        Rig(**{name: value})
    assert name in str(refused.value) and str(value) in str(refused.value)


def test_settings_the_data_classes_are_frozen():
    api = peers()
    one = api.Item(id="m1", since=T0)
    assert (one.when, one.after_s, one.text) == ("after", None, "")
    for made in (one, api.State(), api.Condition("live", T0), api.View("agent-a", (), {})):
        field = dataclasses.fields(made)[0].name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(made, field, None)


# --------------------------------------------------------------------------- #
# test_frames
# --------------------------------------------------------------------------- #
def shown(rig: Rig) -> tuple:
    """All that a test can see of the held state."""
    view = rig.it.view("agent-a")
    return ([(p.kind, p.emitter, p.fragment, p.items, p.as_of) for p in view.parts],
            {name: found.state for name, found in view.conditions.items()})


def holding(**fields) -> Rig:
    """A Rig that holds ``kept``, which is told."""
    rig = Rig()
    rig.send(item("kept"), **fields)
    assert told(rig.tell()) == [["kept"]]
    return rig


@pytest.mark.parametrize("extra", [
    {"colour": "red"}, {"stamped_by": "host", "request_id": "r", "reply_to": "x", "deadline": 1}])
def test_frames_an_unknown_field_is_ignored(extra):
    rig = holding()
    rig.send(item("m1", colour="red"), item("m2", "after", ago(5)), **extra)
    rig.step()
    assert rig.held() == {"mail": ["m1", "m2"]}
    assert (rig.count("accepted"), rig.count("bad-frame")) == (2, 0)


@pytest.mark.parametrize("label", sorted(BROKEN))
def test_frames_a_broken_one_changes_nothing_and_is_counted(label):
    rig = holding()
    before = shown(rig)
    rig.feed(broken(label), MAIL)
    assert rig.step() == []
    assert shown(rig) == before
    assert (rig.count("bad-frame"), rig.count("accepted")) == (1, 1)


@pytest.mark.parametrize("value", [None, "2 mail", 7, [], {}])
def test_frames_a_value_that_is_no_frame_is_counted(value):
    rig = holding()
    before = shown(rig)
    carry(rig, MAIL, MessageType.STATE, value)
    assert rig.step() == []
    assert shown(rig) == before
    assert (rig.count("bad-frame"), rig.count("accepted")) == (1, 1)


@pytest.mark.parametrize("version", [2, 17])
def test_frames_a_newer_version_changes_nothing_and_is_counted(version):
    rig = holding()
    before = shown(rig)
    rig.send(item("m1"), v=version)
    assert rig.step() == []
    assert shown(rig) == before
    assert (rig.count("newer-version"), rig.count("bad-frame")) == (1, 0)


@pytest.mark.parametrize("emitter", ["mail", "post"])
def test_frames_an_older_instance_is_refused_while_the_newer_speaks(emitter):
    """The instance decides, whatever the emitter's name; 2.9 periods is still speaking."""
    rig = holding(instance=NEWER)
    before = shown(rig)
    rig.send(item("old"), instance=OLDER, emitter=emitter)
    assert rig.step() == [] and shown(rig) == before
    rig.walk(85)
    rig.send(item("old"), instance=OLDER, emitter=emitter)
    assert rig.step() == [] and rig.held() == {"mail": ["kept"]}
    assert (rig.count("older-instance"), rig.count("accepted")) == (2, 1)
    rig.walk(5)
    rig.send(item("old"), instance=OLDER, emitter=emitter)
    rig.step()
    assert rig.held() == {"mail": ["old"]}
    assert (rig.count("older-instance"), rig.count("accepted")) == (2, 2)


def test_frames_an_older_instance_counts_again_after_the_newer_says_goodbye():
    rig = holding(instance=NEWER)
    rig.send(instance=NEWER, status="stopping")
    rig.step()
    rig.send(item("old"), instance=OLDER)
    rig.step()
    assert rig.held() == {"mail": ["old"]}
    assert rig.count("older-instance") == 0


def test_frames_a_newer_instance_takes_over_at_once():
    rig = holding(instance=OLDER)
    rig.send(item("new"), instance=NEWER, emitter="post")
    rig.step()
    assert rig.held() == {"mail": ["new"]}


# --------------------------------------------------------------------------- #
# test_nobody_waits
# --------------------------------------------------------------------------- #
def in_thread(work) -> threading.Event:
    """Run *work* in its own thread; the event says that it came back."""
    done = threading.Event()
    threading.Thread(target=lambda: (work(), done.set()), daemon=True).start()
    return done


class Blocked:
    """A started Collector with a worker, whose ``deliver`` hangs until ``release`` is set."""

    def __init__(self):
        api, self.bus = peers(), ComposeIOBus()
        self.entered, self.release = threading.Event(), threading.Event()
        outer = self

        class Listener(api.Collector):
            accepts = ("notice/*",)

            def deliver(self, digest):
                outer.entered.set()
                outer.release.wait(20)
                return True
        self.it = Listener(self.bus, store=api.MemoryStore())
        self.it.start()

    def publish(self, item_id: str) -> threading.Event:
        now = datetime.now(timezone.utc)
        value = frame(item(item_id, since=now), as_of=now)
        return in_thread(lambda: self.bus.publish_state(MAIL, value))


def test_nobody_waits_a_publish_returns_while_deliver_is_blocked():
    it = Blocked()
    try:
        assert it.publish("m1").wait(5)
        assert it.entered.wait(5)
        assert it.publish("m2").wait(5)
        assert in_thread(lambda: (it.it.view("agent-a"), it.it.counts())).wait(5)
        assert not it.release.is_set()
        assert in_thread(it.it.stop).wait(6)  # at most 2 s, and room for a loaded machine
    finally:
        it.release.set()


def _raise(digest):
    raise RuntimeError("the receiver is down")


@pytest.mark.parametrize("bad", [_raise, lambda digest: False, lambda digest: True])
def test_nobody_waits_one_audience_does_not_stop_another(bad):
    """It raises, says "not now" or leaves its ticket open, for the one or for the other."""
    for slow, other in (("agent-a", "agent-b"), ("agent-b", "agent-a")):
        rig = Rig()
        rig.answer = lambda digest, slow=slow: bad(digest) if digest.audience == slow else True
        for turn in range(3):
            for audience in ("agent-a", "agent-b"):
                rig.send(item(f"m{turn}"), audience=audience)
            new = [digest for digest in rig.step() if digest.audience == other]
            assert told(new) == [[f"m{turn}"]]
            assert rig.it.confirmed(new[0].ticket)


@pytest.mark.parametrize("own_thread", [False, True])
def test_nobody_waits_deliver_itself_may_ask_and_confirm(own_thread):
    rig, answers, came_back = Rig(), [], []

    def confirm(digest):
        def work():
            answers.append((rig.it.confirmed(digest.ticket), ids(rig.it.view("agent-a")),
                            rig.it.counts()["accepted"]))
        if own_thread:
            came_back.append(in_thread(work).wait(5))
        else:
            work()
        return True
    rig.answer = confirm
    rig.send(item("m1"))
    assert told(rig.step()) == [["m1"]]
    assert came_back == [True] * own_thread
    assert answers == [(True, {"mail": ["m1"]}, 1)]
    assert rig.walk(130) == []


# --------------------------------------------------------------------------- #
# test_silence
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [None, "unreadable", "stopping"])
def test_silence_an_item_stays_and_is_told_and_marked(status):
    """More than 100 periods without an ``ok`` frame; the item comes due in the middle."""
    rig = Rig()
    made = rig.clock.wall
    rig.send(item("m1", "after", T0, after_s=110, text="Disk full"), period_s=1)
    rig.step()
    assert rig.part().as_of is None

    def say():
        if status is not None:
            rig.send(status=status, period_s=1)
    assert rig.walk(108, say) == []
    digests = rig.walk(2, say)
    assert told(digests) == [["m1"]]
    assert digests[0].parts[0].as_of == made
    assert rig.it.confirmed(digests[0].ticket)
    assert rig.walk(100, say) == []
    part = rig.part()
    assert ([one.id for one in part.items], part.fragment, part.as_of) == (["m1"], "1 mail", made)
    assert (part.items[0].text, part.items[0].since) == ("Disk full", T0)


def test_silence_the_mark_comes_at_three_periods_and_goes_with_the_next_ok_frame():
    rig = Rig()
    rig.step(1)
    rig.send(item("m1"), period_s=10)
    made = rig.clock.wall
    rig.step()
    rig.walk(29)
    assert rig.part().as_of is None
    rig.walk(1)
    assert rig.part().as_of == made
    rig.send(item("m1"), period_s=10)
    rig.step()
    assert rig.part().as_of is None


@pytest.mark.parametrize("status", ["unreadable", "stopping"])
def test_silence_the_mark_comes_at_once_when_the_source_says_so(status):
    rig = holding()
    rig.step(5)
    rig.send(status=status)
    rig.step()
    assert (rig.held(), rig.part().as_of) == ({"mail": ["kept"]}, T0)


@pytest.mark.parametrize("status", [None, "unreadable", "stopping"])
def test_silence_an_item_ends_with_its_validity(status):
    """90 s after the last ``ok`` frame, whatever other frames come; it isn't told after."""
    rig = Rig()
    rig.send(item("m1", "after", T0, after_s=95), validity_s=90)
    rig.step()

    def say():
        if status is not None:
            rig.send(status=status, validity_s=90)
    rig.walk(89, say)
    assert rig.held() == {"mail": ["m1"]}
    rig.walk(2, say)
    assert rig.held().get("mail", []) == []
    assert rig.walk(30, say) == []


def test_silence_validity_counts_from_the_last_ok_frame():
    rig = Rig()
    for _ in range(5):
        rig.send(item("m1", "ride"), validity_s=90)
        rig.walk(60)
        assert rig.held() == {"mail": ["m1"]}


# --------------------------------------------------------------------------- #
# test_goodbye, the Collector's half (the Emitter's is in test_peers_emitter.py)
# --------------------------------------------------------------------------- #
def test_goodbye_an_empty_ok_frame_takes_the_last_item():
    rig = holding()
    rig.send()
    rig.step()
    assert rig.held().get("mail", []) == []


def test_goodbye_an_audience_that_left_keeps_its_items_and_marks():
    rig = holding()
    rig.send(item("other"), audience="agent-b")
    assert told(rig.tell()) == [["other"]]
    for _ in range(40):
        rig.send(item("other"), audience="agent-b")
        assert rig.walk(5) == []
    assert (rig.held(), rig.part().as_of) == ({"mail": ["kept"]}, T0)
    rig.send(item("kept"))
    assert rig.walk(5) == []


# --------------------------------------------------------------------------- #
# test_conditions
# --------------------------------------------------------------------------- #
def condition(rig: Rig, emitter: str = "mail") -> tuple:
    found = rig.it.view("agent-a").conditions[emitter]
    return found.state, found.since


def test_conditions_an_expected_emitter_that_never_spoke():
    rig = Rig(expects=("mail",))
    assert condition(rig) == ("not-heard-yet", T0)
    rig.walk(500)
    assert condition(rig) == ("not-heard-yet", T0)
    rig.send()
    rig.step()
    assert condition(rig) == ("live", rig.clock.wall)


def test_conditions_hold_each_emitter_heard_for_every_audience():
    rig = Rig(expects=("disk",))
    rig.send(audience="agent-b", emitter="post")
    rig.step()
    for audience in ("agent-a", "agent-b"):
        found = rig.it.view(audience).conditions
        assert {name: one.state for name, one in found.items()} == {
            "disk": "not-heard-yet", "post": "live"}


def test_conditions_silent_at_three_periods_and_not_before():
    rig = Rig(expects=("mail",))
    rig.send(period_s=10)
    rig.step()
    first = rig.clock.wall
    rig.walk(29)
    assert condition(rig) == ("live", first)
    rig.walk(1)
    silent = rig.clock.wall
    assert condition(rig) == ("silent", silent)
    rig.walk(100)
    assert condition(rig) == ("silent", silent)
    rig.send(period_s=10)
    rig.step()
    assert condition(rig) == ("live", rig.clock.wall)


@pytest.mark.parametrize("before,after", [(10, 40), (40, 10)])
def test_conditions_follow_a_change_of_period(before, after):
    rig = Rig()
    rig.send(period_s=before)
    rig.walk(5)
    rig.send(period_s=after)
    rig.step()
    rig.walk(3 * after - 1)
    assert rig.state() == "live"
    rig.walk(1)
    assert rig.state() == "silent"


def test_conditions_stopped_is_the_first_that_holds():
    """Not silent after three periods; a later frame under another name makes it live."""
    rig = Rig()
    rig.send(period_s=1)
    rig.step()
    rig.send(period_s=1, status="stopping")
    rig.step()
    stopped = rig.clock.wall
    rig.walk(100)
    assert condition(rig) == ("stopped", stopped)
    rig.send(audience="agent-b")
    rig.step()
    assert condition(rig) == ("live", rig.clock.wall)


def test_conditions_unreadable_then_silent():
    rig = Rig()
    rig.send(period_s=10)
    rig.walk(5)
    rig.send(period_s=10, status="unreadable")
    rig.step()
    unreadable = rig.clock.wall
    rig.walk(29)
    assert condition(rig) == ("unreadable", unreadable)
    rig.walk(1)
    assert condition(rig) == ("silent", rig.clock.wall)


def test_conditions_one_unreadable_name_is_enough_until_its_frame_is_old():
    """An audience that left while its frame was ``unreadable`` holds its emitter up for
    three periods, not for ever."""
    rig = Rig()
    rig.send(period_s=10, status="unreadable")
    rig.step()

    def speak():
        rig.send(period_s=10, audience="agent-b")
    rig.walk(29, speak)
    assert rig.state() == "unreadable"
    rig.walk(1, speak)
    assert condition(rig) == ("live", rig.clock.wall)


def test_conditions_unreadable_ends_with_an_ok_frame_of_that_name():
    rig = Rig()
    rig.send(status="unreadable")
    rig.step()
    rig.send(audience="agent-b")
    rig.step()
    assert rig.state() == "unreadable"
    rig.send()
    rig.step()
    assert rig.state() == "live"


# --------------------------------------------------------------------------- #
# test_away
# --------------------------------------------------------------------------- #
def test_away_a_step_an_hour_late_calls_nobody_silent_for_one_period():
    rig = Rig(expects=("mail",))
    rig.send(item("m1", "ride"), validity_s=90)
    rig.step()
    live = rig.clock.wall
    rig.step(3600)
    assert (condition(rig), rig.held()) == (("live", live), {"mail": ["m1"]})
    rig.walk(29)
    assert (condition(rig), rig.held()) == (("live", live), {"mail": ["m1"]})
    rig.walk(2)
    assert rig.state() == "silent"
    assert rig.held().get("mail", []) == []


def test_away_an_emitter_that_speaks_stays_live_through_it():
    rig = Rig(expects=("mail",))
    rig.send(item("m1", "ride"), validity_s=90)
    rig.step()
    live = rig.clock.wall
    for _ in range(3):
        rig.step(3600)
        assert condition(rig) == ("live", live)
        rig.walk(25)
        rig.send(item("m1", "ride"), validity_s=90)
        rig.walk(80)
        assert (condition(rig), rig.held()) == (("live", live), {"mail": ["m1"]})


def test_away_one_silent_before_stays_silent():
    rig = Rig()
    rig.send(period_s=10)
    rig.walk(40)
    found = condition(rig)
    assert found[0] == "silent"
    rig.step(3600)
    assert condition(rig) == found


def test_away_begins_only_above_five_ticks():
    rig = Rig()
    rig.send(period_s=1)
    rig.step()
    rig.step(4)
    assert rig.state() == "silent"


@pytest.mark.parametrize("jump", [-3600, -300, 300, 3600])
def test_away_a_jump_of_the_wall_clock_changes_no_state(jump):
    """Neither silent by the wall clock, nor away by it."""
    rig = Rig(expects=("mail", "disk"))
    rig.send(item("m1", "ride"), validity_s=90)
    rig.step()
    before = condition(rig), condition(rig, "disk")
    rig.step(1, wall=jump)
    assert (condition(rig), condition(rig, "disk")) == before
    rig.walk(88)
    assert (condition(rig), rig.held()) == (before[0], {"mail": ["m1"]})
    rig.walk(1)
    assert rig.state() == "silent" and condition(rig, "disk") == before[1]
    rig.step(1, wall=jump)
    assert (rig.state(), rig.held().get("mail", [])) == ("silent", [])
