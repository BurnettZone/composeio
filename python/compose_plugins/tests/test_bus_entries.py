"""The refusals of the key ``bus`` for entries that are wrong in more than one way: what is named,
in which order, and that a wrong entry is never also called a duplicate."""
from __future__ import annotations

import pytest

from compose_plugins.manifest import _validate_bus


def refusals(bus, domain="p") -> list:
    got: list = []
    _validate_bus(bus, domain, lambda field, message: got.append((field, message)))
    return got


def test_the_namespace_comes_before_the_type_and_each_is_named():
    got = refusals({"publishes": [{"namespace": "plugins/q/a", "type": "HEARTBEAT"}],
                    "subscribes": []})
    assert [field for field, _ in got] == ["bus.publishes[0].namespace", "bus.publishes[0].type"]
    assert "outside this plug-in's own namespace plugins/p/" in got[0][1]
    assert "reserved to kernel/host traffic" in got[1][1]


@pytest.mark.parametrize("namespace", [5, None, ["plugins/p/a"], {"x": 1}])
def test_a_namespace_that_is_no_text_is_named(namespace):
    got = refusals({"publishes": [{"namespace": namespace, "type": "STATE"}], "subscribes": []})
    assert got == [("bus.publishes[0].namespace", f"{namespace!r} must be a string")]


@pytest.mark.parametrize("entry", [{"namespace": "plugins/p/a"}, {"type": "STATE"},
                                   {"namespace": "plugins/q/a", "type": "STATE"},
                                   {"namespace": "plugins/p/a", "type": "TICK"}])
def test_a_wrong_entry_twice_is_no_duplicate(entry):
    got = refusals({"publishes": [entry, dict(entry)], "subscribes": []})
    first, second = got
    assert second == (first[0].replace("[0]", "[1]"), first[1])
    assert "duplicate" not in first[1]


def test_a_right_entry_twice_is_a_duplicate_in_its_own_list_only():
    entry = {"namespace": "plugins/p/a", "type": "STATE"}
    got = refusals({"publishes": [entry, entry], "subscribes": [entry]})
    assert got == [("bus.publishes[1]", "duplicate {namespace: 'plugins/p/a', type: 'STATE'} "
                                        "within bus.publishes")]
