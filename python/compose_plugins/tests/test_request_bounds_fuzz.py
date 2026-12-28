"""TEST-REQREP-BOUNDS-FUZZ ([SPEC:REQREP-REQUEST-REPLY], REQ-REQREP-FIELD-BOUNDS): random askers that
break the first table of SCHEMA-REQREP-FIELD-BOUNDS, through the host and real children.

Fixed seeds; ``FUZZ_SCALE`` (default 1, 20 for the long run) multiplies the steps. 1 to 64 random
askers a step: carried peers inside the host and a real child asker that writes raw lines. They
send ids of 0, 1, 64, 65 and 100,000 characters and of every character class; deadlines at
-1 ms, 0, 300 s, 300 s + 1 ms and 9999-12-31; verbs of every shape; payloads of 0, 64 KiB,
64 KiB + 1 B and 300 KiB; ``idem_key`` of 0, 128 and 129 characters; unknown fields; unicode and
control characters; forged stamps and forged ``reply_to``; publishes to every other name under
``verbs/`` and ``replies/``; floods and silences. Owners and bridges are not fuzzed here.

Red at the first step where an assert fails, and when a seed never reaches its limits:
count_problems after every step (an owner's pending count or weight above its limit; a verb with
more than one owner; a pending entry older than its deadline plus ``reply_grace_s``);
Measure.step after every step (a step over 1 s, more than one ending for one request, the process
grown by more than 192 MiB); and at the end of each seed every counter of ``asserts-reached``
above 0. A host RESTART is not fuzzed here: it is test_restart_replays_no_request.
"""
from __future__ import annotations

import os
import random
import time
from datetime import timedelta

import psutil
import pytest

from compose_plugins.requests import REPLY_GRACE_S, request_namespace, utc_text
from reqrep_helpers import VERB, Desk, TOwner, asked

SEEDS = (11, 23, 37)
SCALE = int(os.environ.get("FUZZ_SCALE", "1"))
STEPS = 30 * SCALE
REACHED = ("bad-request", "no-reply", "busy", "newer-version", "unstamped", "not-allowed",
           "unknown-verb", "verbs-publishes-refused")
GROWTH_MAX = 192 * 1024 * 1024
VERBS = (VERB, "slow", "watched", "nobody", "secret")
CLASSES = ("abc", "ABC", "019", "_-", ".:", "é", "\x00", "\n", " ", "/", "日本")


def _text(rng: random.Random, length: int) -> str:
    pool = rng.choice(CLASSES)
    return (pool * (length // len(pool) + 1))[:length]


def _deadline(rng: random.Random, now):
    pick = rng.randrange(6)
    if pick == 5:
        return "9999-12-31T23:59:59.999Z"
    return utc_text(now + [timedelta(milliseconds=-1), timedelta(0), timedelta(seconds=300),
                           timedelta(seconds=300, milliseconds=1),
                           timedelta(seconds=rng.uniform(0.5, 4))][pick])


def _break_id(rng, body, now):
    body["request_id"] = _text(rng, rng.choice((0, 1, 64, 65, 100_000)))


def _break_deadline(rng, body, now):
    body["deadline"] = _deadline(rng, now)


def _break_verb(rng, body, now):
    body["verb"] = rng.choice(("Operator", "a.b.c", "x" * 33, "", 7, None, "日本"))


def _break_payload(rng, body, now):
    body["payload"] = {"b": "x" * rng.choice((0, 65536 - 8, 65537 - 8, 300 * 1024))}


def _break_idem(rng, body, now):
    body["idem_key"] = "k" * rng.choice((0, 128, 129))


def _add_unknown(rng, body, now):
    body[_text(rng, rng.randrange(1, 40))] = _text(rng, rng.randrange(0, 2000))


def _forge(rng, body, now):
    body[rng.choice(("stamped_by", "bus_id", "reply_to"))] = rng.choice(
        ("plugin:printer", "replies/plugin/printer", "bus-other", "bridge:b1"))


def _break_v(rng, body, now):
    body["v"] = rng.choice((0, 2, 3, "1", True, 1.0))


#: each breaks one field of the first table (or none: the last ones leave it right)
FAULTS = (_break_id, _break_deadline, _break_verb, _break_payload, _break_idem, _add_unknown,
          _forge, _break_v)
OTHER_NAMES = ("verbs/x/other", "verbs/x/request/y", "replies/plugin/printer", "verbs/x/owner")


def _message(rng: random.Random, now) -> "tuple[str, object]":
    """One (name, message) of a random asker: mostly a request with one field broken."""
    verb = rng.choice(VERBS)
    body = asked(f"f-{rng.randrange(10 ** 9)}", verb, now=now)
    body["deadline"] = utc_text(now + timedelta(seconds=rng.uniform(0.5, 4)))
    fault = rng.randrange(14)
    if fault < len(FAULTS):
        FAULTS[fault](rng, body, now)
    elif fault == len(FAULTS):
        return rng.choice(OTHER_NAMES), body
    elif fault == len(FAULTS) + 1:
        return request_namespace(verb), rng.choice(([1], "text", 3, None))
    return request_namespace(verb), body


class Measure:
    def __init__(self, host):
        self.endings: "dict[int, int]" = {}
        self.rss = psutil.Process().memory_info().rss
        real = host._end

        def counted(pend, outcome, stamp=None):
            if host._pending.get(pend.key) is pend:
                self.endings[pend.seq] = self.endings.get(pend.seq, 0) + 1
            return real(pend, outcome, stamp)
        host._end = counted

    def step(self, took: float) -> "list[str]":
        problems = [f"a step took {took:.2f} s"] if took > 1.0 else []
        problems += [f"request {seq} ended {n} times" for seq, n in self.endings.items() if n > 1]
        grown = psutil.Process().memory_info().rss - self.rss
        if grown > GROWTH_MAX:
            problems.append(f"the process grew by {grown} bytes")
        return problems


def count_problems(d: Desk) -> "list[str]":
    pm = d.pm
    out = []
    for owner, (count, weight) in list(pm._load.items()):
        if count > pm._limit or weight > pm._weight:
            out.append(f"owner {owner}: {count} pending, {weight} bytes")
    owners = [v for v in VERBS if pm._owner_of(v)[0] is not None]
    if len(set(owners)) != len(owners):
        out.append("a verb with more than one owner")
    late = pm.wall() - timedelta(seconds=REPLY_GRACE_S)
    for (stamp, rid), pend in list(pm._pending.items()):
        deadline = next((d0 for d0, seq, key in pm._deadlines if seq == pend.seq), None)
        if deadline is not None and deadline < late:
            out.append(f"pending {stamp} {rid} is older than its deadline + grace")
    return out


def run_seed(d: Desk, seed: int) -> None:
    rng = random.Random(seed)
    pm = d.pm
    pm.wall = d.clock
    measure = Measure(pm)
    peers = [d.pm.carry(f"harness:fuzz-{n}") for n in range(64)]
    for n in range(0, 64, 2):                     # half of them may ask the owned verbs
        for verb in (VERB, "slow", "watched", "nobody"):
            d.allowed.add((f"harness:fuzz-{n}", verb))
    for _ in range(STEPS):
        if rng.random() < 0.1:                    # a silence
            d.clock.step(rng.uniform(0, 3))
            pm._call(pm._expire_due)
            continue
        start = time.monotonic()
        for peer in rng.sample(peers, rng.randint(1, 64)):
            name, body = _message(rng, d.clock())
            for n in range(rng.choice((1, 1, 1, 30))):     # now and then a flood
                if n and isinstance(body, dict) and isinstance(body.get("request_id"), str):
                    body = dict(body, request_id=f"{body['request_id'][:50]}-{n}")
                peer.publish(name, body)
        d.settle()
        took = time.monotonic() - start
        said = [_message(rng, d.clock()) for _ in range(rng.randint(1, 6))]
        d.do("raw1", say=[[n, b] for n, b in said])
        d.clock.step(rng.uniform(0, 3))
        pm._call(pm._expire_due)
        problems = count_problems(d) + measure.step(took)
        assert not problems, problems
    counts = pm.counts()
    unreached = [k for k in REACHED if counts[k] == 0]
    assert not unreached, (seed, unreached, counts)
    assert pm.running("watcher").counts()["events_dropped"] > 0


@pytest.mark.parametrize("seed", SEEDS)
def test_request_bounds_fuzz(tmp_path, seed):
    """TEST-REQREP-BOUNDS-FUZZ, one fixed seed."""
    d = Desk(tmp_path, host_verbs=["slow", "watched"], request_queue_limit=16, queue_limit=10,
             write_timeout_s=300)
    try:
        slow, watched = TOwner("slow", mode="hang"), TOwner("watched")
        d.pm.register_owner(slow)
        d.pm.register_owner(watched)
        d.add("owner1", {"answers": [VERB]}, mode="answer")
        d.add("raw1", {"asks": [VERB, "slow"]})
        d.add("watcher", {"watches": ["watched"]})
        d.hang("watcher")
        run_seed(d, seed)
        slow.release.set()
    finally:
        d.close()
