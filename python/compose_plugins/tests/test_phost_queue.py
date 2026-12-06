"""A host never waits for a plug-in: the queue and the writer thread of each one, what a full
queue drops, and a plug-in that stays stuck (PHOST-API, PHOST-R-WRITE, PHOST-R-QUEUE,
PHOST-R-STUCK). Real child processes, stopped with SIGSTOP to hang."""
from __future__ import annotations

import inspect
import os
import random
import signal
import threading
import time

import psutil
import pytest
from composebus.bus import ComposeIOBus

from compose_plugins import runner as R
from compose_plugins.lifecycle import PluginManager

from phost_helpers import (  # noqa: F401 - bench and desk are fixtures
    BIG, LONG, DeafLink, SlowLink, bench, desk, gone, hang, host_clock, read_lines, within,
)
from wave2_helpers import wait_for

JOB = "plugins/printer/job"
BLOB = [JOB, "EVENT", {"blob": BIG}]
STUCK = "failed(link broken: nothing read for 2s)"


def event(n) -> tuple:
    return (JOB, "EVENT", {"n": n})


def state(name, value) -> tuple:
    return (f"plugins/printer/{name}", "STATE", value)


def arrived(bench, plugin, count: int) -> list:  # noqa: F811
    """Let a jammed plug-in go on: the messages that came after the 1 MB. ``count`` of them are
    waited for, so that the queue is empty when one more is sent to show the end."""
    os.kill(plugin.pid, signal.SIGCONT)
    assert wait_for(lambda: len(bench.got()) > count, LONG), bench.got()
    lines = bench.got_until({"end": True})
    assert lines[0] == BLOB
    return [tuple(x) for x in lines[1:]]


# --------------------------------------------------------------------------- #
# PHOST-API
# --------------------------------------------------------------------------- #
def test_api_the_new_arguments_have_the_stated_defaults():
    got = inspect.signature(R.SubprocessPlugin.__init__).parameters
    want = {"notice_publishes": (), "notice_subscribes": (), "queue_limit": 1000,
            "write_timeout_s": 300.0, "steady": time.monotonic}
    assert {k: got[k].default for k in want if k in got} == want
    got = inspect.signature(PluginManager.__init__).parameters
    want = {"host_kinds": (), "queue_limit": 1000, "write_timeout_s": 300.0}
    assert {k: got[k].default for k in want if k in got} == want


BAD_NUMBERS = [{"queue_limit": 0}, {"queue_limit": -1}, {"write_timeout_s": 0},
               {"write_timeout_s": -1.0}]


@pytest.mark.parametrize("bad", BAD_NUMBERS, ids=str)
def test_api_a_plugin_refuses_a_wrong_number(bad):
    with pytest.raises(ValueError):
        R.SubprocessPlugin(domain="printer", entry="printer.plugin:P", sys_path=[], config={},
                           bus=None, publishes=set(), subscribes=set(), on_status=print, **bad)


@pytest.mark.parametrize("bad", BAD_NUMBERS + [
    {"host_kinds": [kind]} for kind in ("Mail", "", "1x", "a/b", "*", "notice/operator/mail",
                                        "k" * 33)], ids=str)
def test_api_a_manager_refuses_a_wrong_number_or_kind(desk, bad):  # noqa: F811
    with pytest.raises(ValueError):
        desk(**bad)


def test_api_link_counts_is_empty_without_a_process(desk):  # noqa: F811
    d = desk()
    assert d.pm.link_counts("printer") == {}
    d.install(d.source(contract="0.5"))
    assert d.pm.link_counts("printer") == {}
    d.enable()
    none = {"states_replaced": 0, "events_dropped": 0, "publishes_refused": 0}
    assert d.pm.link_counts("printer") == none == d.pm.running("printer").counts()
    d.pm.disable("printer", operator="op")
    assert d.pm.link_counts("printer") == {}


def test_api_link_counts_is_empty_for_a_plugin_inside_the_host(desk):  # noqa: F811
    d = desk(level="inprocess")
    d.install(d.source(contract="0.5"))
    d.enable()
    assert d.pm.link_counts("printer") == {}


# --------------------------------------------------------------------------- #
# PHOST-R-WRITE
# --------------------------------------------------------------------------- #
def ask(bench, pongs: dict, n: int) -> float:  # noqa: F811
    """How long the other plug-in takes to answer a message that the hung one gets first."""
    began = time.monotonic()
    threading.Thread(target=bench.bus.publish_event, daemon=True,
                     args=("plugins/shared/ping", "e", {"n": n}, "test")).start()
    assert wait_for(lambda: n in pongs, 2.0), "another plug-in waits over 2 s"
    return pongs[n] - began


def test_never_reads(bench):  # noqa: F811
    hung, other = bench.running("printer"), bench.running("scanner")
    pongs, ticks = {}, []
    bench.bus.on_message(lambda m: m.namespace == "plugins/scanner/pong"
                         and pongs.setdefault(m.data["n"], time.monotonic()))
    hang(hung.pid)

    def beat(now):
        for n in range(10):
            bench.bus.publish_event(JOB, "e", {"tick": n}, "test")
        ticks.append(now)

    def jobs():
        for n in range(4900):
            bench.bus.publish_event(JOB, "e", {"n": n}, "test")

    with host_clock(beat):
        sender = threading.Thread(target=jobs, daemon=True)
        sender.start()
        slowest = max(ask(bench, pongs, n) for n in range(10))
        sender.join(LONG)
        assert not sender.is_alive(), "the host waits for a plug-in that doesn't read"
        assert wait_for(lambda: len(ticks) >= 10, LONG), "the host's clock stands"
        so_far = len(ticks)                      # 5,000 events are sent: it still goes on
        assert wait_for(lambda: len(ticks) > so_far + 3, LONG), "the host's clock stands"
        slowest = max(slowest, *(ask(bench, pongs, n) for n in range(10, 20)))
        within(LONG, hung.counts)                # nor does a reader of the counts wait
    print(f"slowest answer of the other plug-in: {slowest:.3f} s (limit 2 s)")
    assert hung.status == "running" == other.status


# --------------------------------------------------------------------------- #
# PHOST-R-QUEUE
# --------------------------------------------------------------------------- #
def test_overflow(bench):  # noqa: F811
    plugin = bench.jammed(queue_limit=10)
    bench.send(*(event(n) for n in range(500)))
    counts = {"states_replaced": 0, "events_dropped": 490, "publishes_refused": 0}
    assert plugin.counts() == counts
    assert arrived(bench, plugin, 10) == [event(n) for n in range(10)]
    assert plugin.counts() == counts


def test_overflow_keeps_a_state_whose_name_does_not_wait(bench):  # noqa: F811
    plugin = bench.jammed(queue_limit=10)
    bench.send(*(event(n) for n in range(12)), state("s0", 1), state("s1", 1), event(12))
    assert plugin.counts()["events_dropped"] == 3
    assert arrived(bench, plugin, 12) == [event(n) for n in range(10)] + [state("s0", 1),
                                                                          state("s1", 1)]
    assert plugin.counts()["states_replaced"] == 0


class EagerBus(ComposeIOBus):
    """A bus on which an event is published in the very moment that a plug-in listens."""

    def on_message(self, callback):
        super().on_message(callback)
        if getattr(self, "eager", False):
            self.eager = False
            self.publish_event(JOB, "e", {"early": True}, source="test")


def test_overflow_configure_and_start_go_first_and_do_not_count(bench):  # noqa: F811
    bench.bus = EagerBus(bus_id="host")
    bench.bus.eager = True
    plugin = bench.start(queue_limit=1)
    assert not bench.bus.eager
    assert plugin.status == "running", plugin.status
    early = [JOB, "EVENT", {"early": True}]
    assert wait_for(lambda: bench.got() == [early], LONG), bench.got()
    assert plugin.counts()["events_dropped"] == 0


def test_overflow_stop_goes_after_what_waits(bench):  # noqa: F811
    plugin = bench.jammed(queue_limit=10)
    bench.send(*(event(n) for n in range(10)))
    stopper = threading.Thread(target=plugin.stop, daemon=True)
    stopper.start()
    os.kill(plugin.pid, signal.SIGCONT)
    stopper.join(LONG)
    assert not stopper.is_alive()
    assert plugin.status == "stopped"
    assert bench.got() == [BLOB, *(list(event(n)) for n in range(10)), ["stop"]]


def test_newest_state(bench):  # noqa: F811
    plugin = bench.jammed(queue_limit=10)
    bench.send(state("s0", 1), *(event(n) for n in range(9)), state("s0", 2))
    counts = {"states_replaced": 1, "events_dropped": 0, "publishes_refused": 0}
    assert plugin.counts() == counts
    assert arrived(bench, plugin, 10) == [state("s0", 2)] + [event(n) for n in range(9)]


@pytest.mark.parametrize("order", ["in-turn", "name-by-name"])
def test_newest_state_of_each_of_20_names(bench, order):  # noqa: F811
    plugin = bench.jammed(queue_limit=10)
    pairs = ([(n, v) for v in range(200) for n in range(20)] if order == "in-turn" else
             [(n, v) for n in range(20) for v in range(200)])
    sent = [state(f"s{n}", v) for n, v in pairs]
    waits, _, _ = by_the_rule(10, sent)
    bench.send(*sent)
    came = arrived(bench, plugin, len(waits))
    for n in range(20):
        values = [value for name, _, value in came if name == f"plugins/printer/s{n}"]
        assert values and values[-1] == 199, f"the last value of s{n} is missing"
        assert values == sorted(set(values)), f"s{n}: an older value comes after a newer"
    assert plugin.counts() == {"states_replaced": 4000 - len(came), "events_dropped": 0,
                               "publishes_refused": 0}


def test_newest_state_below_the_limit_all_values_come(bench):  # noqa: F811
    plugin = bench.jammed(queue_limit=10)
    sent = [state("s0", n) for n in range(5)] + [event(0)] + [state("s0", n) for n in range(5, 9)]
    bench.send(*sent)
    assert plugin.counts()["states_replaced"] == 0
    assert arrived(bench, plugin, len(sent)) == sent


def by_the_rule(limit: int, messages: list) -> "tuple[list, int, int]":
    """What waits after ``messages`` came, the states replaced and the events dropped, read
    from the first three statements of PHOST-R-QUEUE, as slowly and plainly as they stand."""
    waits, replaced, dropped = [], 0, 0
    for msg in messages:
        if len(waits) >= limit:
            whole = waits + [msg]
            newest = {m[0]: m for m in whole if m[1] == "STATE"}
            kept, seen = [], set()
            for m in waits:
                if m[1] == "EVENT":
                    kept.append(m)
                elif m[0] not in seen:
                    seen.add(m[0])
                    kept.append(newest[m[0]])
            states = sum(m[1] == "STATE" for m in whole)
            replaced += states - len(newest)
            waits = kept
            if msg[0] in seen:
                continue                         # it stands in the place of the oldest
            if msg[1] == "EVENT" and len(waits) >= limit:
                dropped += 1
                continue
        waits.append(msg)
    return waits, replaced, dropped


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_newest_state_and_events_mixed(bench, seed):  # noqa: F811
    rnd = random.Random(seed)
    sent = [event(n) if rnd.random() < 0.3 else state(f"s{rnd.randrange(8)}", n)
            for n in range(300)]
    waits, replaced, dropped = by_the_rule(12, sent)
    assert replaced and dropped                  # the sample has both
    plugin = bench.jammed(queue_limit=12)
    bench.send(*sent)
    assert plugin.counts() == {"states_replaced": replaced, "events_dropped": dropped,
                               "publishes_refused": 0}
    assert arrived(bench, plugin, len(waits)) == waits


# --------------------------------------------------------------------------- #
# PHOST-R-STUCK
# --------------------------------------------------------------------------- #
def test_stuck_fails(bench):  # noqa: F811
    idle = bench.running("scanner", write_timeout_s=2)
    hang(idle.pid)                               # it hangs too, and has nothing to read
    stuck = bench.running("printer", write_timeout_s=2)
    proc = psutil.Process(stuck.pid)
    hang(stuck.pid)
    began = time.monotonic()
    bench.job({"blob": "x" * BIG})
    assert wait_for(lambda: stuck.status.startswith("failed"), 5 - (time.monotonic() - began)), \
        "not failed after 5 s"
    print(f"failed after {time.monotonic() - began:.2f} s (limit 5 s)")
    assert stuck.status == STUCK
    assert wait_for(lambda: gone(proc), LONG), "its process is left"
    # the idle one hangs longer than this already, and gets some seconds more to go wrong
    assert not wait_for(lambda: idle.status.startswith("failed"), 3), idle.status
    assert idle.is_up()


def test_stuck_fails_only_when_no_byte_is_taken(bench):  # noqa: F811
    """1 MB takes about 5 s here, with pauses of half a second: slow, but never stuck."""
    link = SlowLink(share=100_000, pause=0.5)
    plugin = bench.running(link=link, write_timeout_s=2)
    began = time.monotonic()
    bench.job({"blob": "x" * BIG})
    assert wait_for(lambda: BLOB in bench.got() or plugin.status != "running", LONG)
    assert plugin.status == "running", plugin.status
    assert BLOB in bench.got()
    assert time.monotonic() - began > 2, "the link was too fast to show anything"


def test_stuck_fails_and_resume_starts_it_again(desk):  # noqa: F811
    d = desk(write_timeout_s=2)
    d.install(d.source(contract="0.5"))
    out = d.enable()
    first = d.pm.running("printer").pid
    hang(first)
    within(LONG, d.host.bus().publish_event, JOB, "e", {"blob": "x" * BIG}, "test")
    assert wait_for(lambda: d.pm.status("printer").startswith("failed"), LONG)
    assert d.pm.status("printer") == STUCK
    assert d.pm.resume("printer") == "running"
    assert d.pm.running("printer").pid != first
    within(LONG, d.host.bus().publish_event, JOB, "e", {"n": 1}, "test")
    assert wait_for(lambda: list(event(1)) in read_lines(out), LONG)


def test_stuck_stop(desk):  # noqa: F811
    d = desk(queue_limit=10)
    d.install(d.source(contract="0.5"))
    before = set(threading.enumerate())
    d.enable()
    proc = psutil.Process(d.pm.running("printer").pid)
    hang(proc.pid)

    def fill():
        for data in [{"blob": "x" * BIG}] + [{"n": n} for n in range(50)]:
            d.host.bus().publish_event(JOB, "e", data, "test")
    within(LONG, fill)
    assert d.pm.link_counts("printer")["events_dropped"] >= 39      # the queue is full
    _, took = within(12, lambda: d.pm.disable("printer", operator="op"))
    print(f"disable took {took:.2f} s (limit 12 s)")
    assert gone(proc), "the process is left"
    assert wait_for(lambda: not set(threading.enumerate()) - before - {threading.current_thread()},
                    5), f"left: {set(threading.enumerate()) - before}"
    assert d.pm.state("printer") == "disabled"


def test_start_without_reading(bench):  # noqa: F811
    link, box = DeafLink(), {}
    began = time.monotonic()
    starter = threading.Thread(daemon=True, target=lambda: box.update(plugin=bench.start(
        link=link, config={"out": "x" * BIG}, start_timeout=2)))
    starter.start()
    starter.join(5)
    took = time.monotonic() - began
    assert not starter.is_alive(), "start still waits after 5 s"
    print(f"start took {took:.2f} s (limit 5 s)")
    plugin = box["plugin"]
    assert plugin.status.startswith("failed"), plugin.status
    assert wait_for(lambda: not plugin.is_up() and plugin.proc.poll() is not None, LONG)
