"""The instrument's collections cost what the run holds, not what the session holds.

``weight_run`` (test_bounds_fuzz.py) collects before each reading of memory, about 1,600 times a
run, and test_bounds_faults.py makes the run again for each of the faults of the weight (21 of
them take 20 to 45 s each). A full collection costs what the process holds: with the 5,100 tests of
this folder collected it is 25 ms a call, and that was 41 of the 59 seconds of one fault; the
faults are the first file of the run, so they were the first 1% of the CI log (10 minutes of the
29 on a 2-vCPU Linux), and the cost grew with every test that was added anywhere in the folder.
So the run sets what is there when it starts out of the collector's sight (``gc.freeze``):
tracemalloc measures only what is made after it starts, so nothing that is read changes."""
from __future__ import annotations

import array
import gc
import time

import pytest

import test_bounds_fuzz as FZ
from phost_helpers import bench  # noqa: F401 - a fixture


def test_the_weight_run_collects_with_the_session_out_of_the_collectors_sight(bench, monkeypatch):  # noqa: F811
    already = gc.get_freeze_count()       # some interpreters hold a few hundred objects frozen from the start
    calls = array.array("q", [0, 0])      # [collections with the heap whole, with it set aside]:
    real = gc.collect                     # an array, for tracemalloc must see nothing held that grows

    def spy(*args, **kwargs):
        calls[gc.get_freeze_count() > already + 1000] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(gc, "collect", spy)
    FZ.weight_run(bench, phases=("line",))   # the cheap phase: the collections are the same calls
    monkeypatch.undo()
    whole, set_aside = calls
    assert whole + set_aside >= 3, f"the run was expected to collect a great many times: {calls}"
    assert whole <= 1, (f"{whole} of {whole + set_aside} collections saw the whole heap of the "
                        f"session (one, before it is set aside, is the way in)")
    assert gc.get_freeze_count() <= already, "the run left the session's objects out of the collector"


def test_a_settled_heap_costs_what_is_made_in_it_and_gives_the_heap_back():
    already = gc.get_freeze_count()
    ballast = [[i] for i in range(400_000)]
    gc.collect()

    def one_collection() -> float:
        began = time.perf_counter()
        gc.collect()
        return time.perf_counter() - began

    whole = min(one_collection() for _ in range(3))
    with FZ.settled_heap():
        settled = min(one_collection() for _ in range(3))
        assert gc.get_freeze_count() >= len(ballast)  # all of it, the ballast too
    assert gc.get_freeze_count() <= already
    assert settled < whole / 5, f"a collection of the settled heap took {settled:.4f} s, of the whole {whole:.4f} s"
    assert len(ballast) == 400_000


def test_the_heap_comes_back_when_the_run_ends_in_a_failure():
    already = gc.get_freeze_count()
    with pytest.raises(AssertionError):
        with FZ.settled_heap():
            raise AssertionError("a fault was seen")
    assert gc.get_freeze_count() <= already
