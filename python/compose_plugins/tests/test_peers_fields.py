"""The two fields that the spec got after the first tests: ``tells`` of a Digest
([PEER-R-TOLD]) and ``total`` of a Part ([PEER-R-CURRENT]).

``test_tells_*`` is ``test_tells``, ``test_total_*`` is ``test_total``. The file goes beside
``peers_helpers.py``. Every check uses the public interface only: a Rig, the digests that
``deliver`` is given, and ``view``. ``compose_plugins.peers`` is imported inside a test, so
each test fails on its own while the package is missing."""
from __future__ import annotations

import pytest

from peers_helpers import Rig, ago, ids, item, later, peers


def due(count: int) -> list:
    """*count* ``after`` items that are long due, the oldest first."""
    return [item(f"s{i:02d}", "after", ago(5000 - i)) for i in range(count)]


def tells(digest) -> dict:
    """kind -> the ids that the digest tells, sorted (their order isn't specified)."""
    return {kind: sorted(found) for kind, found in digest.tells.items()}


def parts(shown) -> dict:
    return {part.kind: part for part in shown.parts}


def confirm(rig: Rig, digests: list) -> None:
    assert [rig.it.confirmed(digest.ticket) for digest in digests] == [True] * len(digests)


# --------------------------------------------------------------------------- #
# test_tells
# --------------------------------------------------------------------------- #
def test_tells_has_the_ids_that_the_digest_tells_for_each_kind():
    rig = Rig()
    rig.send(item("m1"))
    rig.send(item("d1"), kind="dsd")
    digest, = rig.step()
    assert tells(digest) == {"mail": ["m1"], "dsd": ["d1"]}
    for found in digest.tells.values():
        assert isinstance(found, tuple) and all(isinstance(one, str) for one in found)


def test_tells_of_a_due_after_item_has_every_untold_after_item_of_its_kind():
    rig = Rig()
    rig.send(item("m15", "after", ago(899)), item("m12", "after", ago(720)))
    digest, = rig.tell()
    assert tells(digest) == {"mail": ["m12", "m15"]}


def test_tells_has_no_ride_item_and_no_kind_that_only_rides():
    rig = Rig()
    rig.send(item("r1", "ride", ago(9000)), item("m1"))
    rig.send(item("c1", "ride", ago(9000)), kind="ctx", fragment="ctx 45%")
    digest, = rig.step()
    assert {kind: sorted(found) for kind, found in ids(digest).items()} == {
        "mail": ["m1", "r1"], "ctx": ["c1"]}  # the control: both ride along
    assert tells(digest) == {"mail": ["m1"]}


def test_tells_has_no_item_that_is_not_told_yet_and_then_has_it_when_it_is():
    rig = Rig()
    rig.send(item("u1"), item("y1", "after", ago(60)))  # a now item tells only itself
    rig.send(item("s1", "after", ago(30)), kind="dsd")  # another kind only shows its count
    digest, = rig.step()
    assert ids(digest)["dsd"] == []  # the control: its kind is in the digest, with no item
    assert tells(digest) == {"mail": ["u1"]}
    confirm(rig, [digest])
    digest, = rig.at(later(840))  # y1 is 900 s old, s1 is 870
    assert tells(digest) == {"mail": ["y1"]}
    confirm(rig, [digest])
    digest, = rig.at(later(870))
    assert tells(digest) == {"dsd": ["s1"]}


def test_tells_has_only_what_this_digest_tells():
    rig = Rig()
    rig.send(item("m1"))
    first, = rig.tell()
    rig.send(item("m1"), item("m2"))
    second, = rig.tell()
    assert (tells(first), tells(second)) == ({"mail": ["m1"]}, {"mail": ["m2"]})


def test_tells_has_the_ids_behind_a_summary():
    rig = Rig(summary_above={"dsd": 3})
    rig.send(*due(4), kind="dsd", fragment="4 dsd")
    digest, = rig.step()
    part, = digest.parts
    assert (part.summary, part.items) == ("4 dsd", ())  # the control: none of them is shown
    assert tells(digest) == {"dsd": ["s00", "s01", "s02", "s03"]}


def test_tells_of_a_now_item_beside_a_summary_has_that_item_and_not_the_summed_up():
    rig = Rig(summary_above={"dsd": 3})
    rig.send(item("u1"), *[item(f"y{i}", "after", ago(60)) for i in range(3)],
             kind="dsd", fragment="4 dsd")
    digest, = rig.step()
    assert (digest.parts[0].summary, ids(digest)) == ("4 dsd", {"dsd": ["u1"]})
    assert tells(digest) == {"dsd": ["u1"]}  # the young ones aren't due, so aren't told

    rig = Rig(summary_above={"dsd": 3})
    rig.send(item("u1"), *due(3), kind="dsd", fragment="4 dsd")
    digest, = rig.step()
    assert ids(digest) == {"dsd": ["u1"]}
    assert tells(digest) == {"dsd": ["s00", "s01", "s02", "u1"]}  # due ones tell their kind


# --------------------------------------------------------------------------- #
# test_total
# --------------------------------------------------------------------------- #
def test_total_of_a_part_is_0_unless_given():
    api = peers()
    made = dict(kind="mail", emitter="mail", fragment="", items=(), summary=None, as_of=None)
    assert api.Part(**made).total == 0
    assert api.Part(**made, total=25).total == 25


@pytest.mark.parametrize("limit", [None, 25, 24, 3])
def test_total_of_25_items_is_25_summed_up_or_not_in_a_view_or_a_digest(limit):
    """The frame holds 20 of the 25: the number of items sent is not the total."""
    rig = Rig(**({} if limit is None else {"summary_above": {"dsd": limit}}))
    rig.send(*due(20), kind="dsd", fragment="25 dsd", total=25)
    digest, = rig.step()
    summed = limit is not None and limit < 25
    for shown in (digest, rig.it.view("agent-a")):
        part = parts(shown)["dsd"]
        # the control: the case is the one that the test says it is
        assert part.summary == ("25 dsd" if summed else None)
        assert len(part.items) == (0 if summed else 20)
        assert part.total == 25
    confirm(rig, [digest])
    assert parts(rig.it.view("agent-a"))["dsd"].total == 25


def test_total_is_that_of_each_part():
    rig = Rig(summary_above={"dsd": 3})
    rig.send(*due(20), kind="dsd", fragment="25 dsd", total=25)
    rig.send(item("m1"), item("m2", "after", ago(5)), item("m3", "ride"))
    digest, = rig.step()
    for shown in (digest, rig.it.view("agent-a")):
        assert {kind: part.total for kind, part in parts(shown).items()} == {"dsd": 25, "mail": 3}


def test_total_follows_the_last_ok_frame():
    rig = Rig()
    for sent, total in ((20, 25), (20, 40), (2, 2)):
        rig.send(*due(sent), kind="dsd", fragment=f"{total} dsd", total=total)
        rig.step()
        assert parts(rig.it.view("agent-a"))["dsd"].total == total


@pytest.mark.parametrize("status", ["unreadable", "stopping"])
def test_total_stays_while_the_source_is_offline(status):
    rig = Rig()
    rig.send(*due(20), kind="dsd", fragment="25 dsd", total=25)
    rig.step()
    rig.send(kind="dsd", status=status)  # a frame that is not ok has a total of 0
    rig.walk(5)
    assert parts(rig.it.view("agent-a"))["dsd"].total == 25
    rig.walk(200)  # and when the source has gone silent too
    assert parts(rig.it.view("agent-a"))["dsd"].total == 25
