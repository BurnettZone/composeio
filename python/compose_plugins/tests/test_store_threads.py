"""``InstallStore.put`` from two threads at once. Each changes the record of another plug-in, and
neither record may be lost: the record is also what says who owns a kind of notice."""
from __future__ import annotations

import json
import threading

import pytest

from compose_plugins.store import InstallStore

ROUNDS = 50
PAIR = ("printer", "scanner")


def put_at_once(stores: "list[InstallStore]") -> "list[BaseException]":
    """One thread for each of the two plug-ins writes ROUNDS records of it; what was raised."""
    both, raised = threading.Barrier(2), []

    def write(store: InstallStore, domain: str) -> None:
        try:
            for n in range(ROUNDS):
                both.wait(10)
                store.put(f"{domain}_{n}", {"domain": domain, "n": n})
        except BaseException as exc:
            raised.append(exc)
            both.abort()                         # the other one needn't wait
    threads = [threading.Thread(target=write, args=pair, daemon=True)
               for pair in zip(stores, PAIR)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads)
    return raised


@pytest.mark.parametrize("objects", [1, 2], ids=["one store", "two stores on one file"])
def test_two_threads_lose_no_record_and_none_raises(tmp_path, objects):
    path = tmp_path / "installs.json"
    stores = [InstallStore(path) for _ in range(objects)] * (3 - objects)
    assert put_at_once(stores) == []
    want = {f"{domain}_{n}": {"domain": domain, "n": n} for domain in PAIR for n in range(ROUNDS)}
    assert json.loads(path.read_text(encoding="utf-8")) == want
    assert stores[0].domains() == sorted(want)


def test_a_put_that_raises_lets_the_next_one_through(tmp_path):
    store = InstallStore(tmp_path / "installs.json")
    with pytest.raises(TypeError):
        store.put("printer", {"x": object()})    # no JSON
    raised = []
    t = threading.Thread(target=lambda: raised.append(store.put("scanner", {"n": 1})), daemon=True)
    t.start()
    t.join(10)
    assert raised == [None] and store.domains() == ["scanner"]
