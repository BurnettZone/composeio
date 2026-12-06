"""The limits of the host for a plug-in in its own process: how many audiences one kind may
reach, how many bytes may wait in its queue, and how long one line from it may be."""
from __future__ import annotations

import json
import logging

import pytest

from compose_plugins import runner as R
from compose_plugins.lifecycle import PluginManager

from phost_helpers import (  # noqa: F401 - bench and desk are fixtures
    LONG, bench, desk, notice, raw_line, within,
)
from wave2_helpers import TestHost, wait_for

MIB = 1024 * 1024


class Steady:
    """A steady clock that moves only when the test says so."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.WARNING, logger="compose_plugins.runner")
    return lambda: [r.getMessage() for r in caplog.records
                    if r.name == "compose_plugins.runner"]


def on_bus(bench, kind="mail") -> list:  # noqa: F811
    return [x[0] for x in bench.heard if x[0].startswith("notice/") and x[0].endswith("/" + kind)]


def to(audiences, kind="mail") -> list:
    return [raw_line(f"notice/{a}/{kind}", "STATE", notice(a, kind)) for a in audiences]


# --------------------------------------------------------------------------- #
# Audiences
# --------------------------------------------------------------------------- #
def test_audiences_limit_is_an_argument_with_a_default():
    assert R.SubprocessPlugin.audiences_limit == 64
    args = dict(domain="printer", entry="printer.plugin:P", sys_path=[], config={}, bus=None,
                publishes=set(), subscribes=set(), on_status=print)
    assert R.SubprocessPlugin(**args, audiences_limit=3).audiences_limit == 3
    with pytest.raises(ValueError, match="audiences_limit"):
        R.SubprocessPlugin(**args, audiences_limit=0)


def test_twenty_thousand_audiences_give_64_on_the_bus(bench, lines):  # noqa: F811
    steady = Steady()
    plugin = bench.running(notice_publishes=["mail", "dsd"], steady=steady)
    audiences = [f"a{n}" for n in range(20_000)]
    bench.do(raw=to(audiences))
    assert on_bus(bench) == [f"notice/a{n}/mail" for n in range(64)]
    assert plugin.counts()["publishes_refused"] == 20_000 - 64
    limited = [x for x in lines() if "audiences" in x]
    assert limited == ['plug-in printer: STATE \'notice/a64/mail\' refused: "mail" has reached '
                       "its 64 audiences of this run"]
    assert len(plugin.refused_frames) == 100
    bench.do(raw=to(["a0", "a63"]))             # one it has reached passes again
    assert on_bus(bench)[64:] == ["notice/a0/mail", "notice/a63/mail"]
    bench.do(raw=to(["b1"], "dsd"))             # each kind has its own
    assert on_bus(bench, "dsd") == ["notice/b1/dsd"]
    steady.now += 60
    bench.do(raw=to(["late"]))
    assert [x for x in lines() if "audiences" in x][1:] == [
        'plug-in printer: STATE \'notice/late/mail\' refused: "mail" has reached its 64 '
        "audiences of this run (19935 more not logged)"]
    assert plugin.status == "running"


def test_the_audiences_start_again_with_a_new_run(desk):  # noqa: F811
    d = desk(audiences_limit=2)
    d.install(d.source(notices={"publishes": ["mail"]}))
    for run in range(2):
        d.enable()
        bus, heard = d.host.bus(), []

        def hear(m, heard=heard):
            if m.source != "test":
                heard.append(m.namespace)
        bus.on_message(hear)
        say = [(f"notice/{a}/mail", "STATE", notice(a, "mail")) for a in "abc"]
        within(LONG, bus.publish_event, "plugins/printer/do", "e", {"say": say, "tag": run},
               "test")
        assert wait_for(lambda: "plugins/printer/done" in heard, LONG)
        assert [n for n in heard if n.startswith("notice/")] == ["notice/a/mail", "notice/b/mail"]
        assert d.pm.link_counts("printer")["publishes_refused"] == 1
        bus.off_message(hear)
        d.pm.disable("printer", operator="op")


def test_the_manager_passes_the_limits_on(tmp_path):
    pm = PluginManager(TestHost(tmp_path / "state", "subprocess"), audiences_limit=5,
                       queue_bytes=1000)
    assert pm._link_limits["audiences_limit"] == 5 and pm._link_limits["queue_bytes"] == 1000
    for wrong in ({"audiences_limit": 0}, {"queue_bytes": 0}):
        with pytest.raises(ValueError, match=next(iter(wrong))):
            PluginManager(TestHost(tmp_path / "s2", "subprocess"), **wrong)
    with pytest.raises(TypeError, match="queue_bites"):
        PluginManager(TestHost(tmp_path / "s3", "subprocess"), queue_bites=1)


# --------------------------------------------------------------------------- #
# Bytes in the queue
# --------------------------------------------------------------------------- #
def test_queue_bytes_is_an_argument_with_a_default():
    assert R.SubprocessPlugin.queue_bytes == 64 * MIB
    args = dict(domain="printer", entry="printer.plugin:P", sys_path=[], config={}, bus=None,
                publishes=set(), subscribes=set(), on_status=print)
    with pytest.raises(ValueError, match="queue_bytes"):
        R.SubprocessPlugin(**args, queue_bytes=0)


def test_events_above_queue_bytes_are_dropped_and_states_kept(bench):  # noqa: F811
    plugin = bench.jammed(queue_bytes=20_000)
    bench.job(*({"pad": "x" * 1000, "n": n} for n in range(100)))
    counts = plugin.counts()
    print("counts:", counts)
    assert 10 <= 100 - counts["events_dropped"] <= 20
    waiting = sum(len(item[1]) for item in plugin._writer._waits)
    assert waiting <= 20_000 + 1200
    before = plugin.counts()["events_dropped"]
    bench.send(*((f"plugins/printer/s{n}", "STATE", {"pad": "y" * 1000, "v": 1})
                 for n in range(3)))
    names = [item[0] for item in plugin._writer._waits if item[0]]
    assert names == [f"plugins/printer/s{n}" for n in range(3)]
    assert plugin.counts()["events_dropped"] == before


def test_a_state_above_queue_bytes_replaces_its_older_one(bench):  # noqa: F811
    plugin = bench.jammed(queue_bytes=5_000)
    bench.send(*(("plugins/printer/s1", "STATE", {"pad": "z" * 1000, "v": v})
                 for v in range(10)))
    values = [json.loads(item[1])["val"]["v"] for item in plugin._writer._waits
              if item[0] == "plugins/printer/s1"]
    print("values that wait:", values, plugin.counts())
    assert values[-1] == 9 and values == sorted(values) and len(values) < 5
    assert plugin.counts()["states_replaced"] == 10 - len(values)


# --------------------------------------------------------------------------- #
# One line from the child
# --------------------------------------------------------------------------- #
def raw_path(bench, data: bytes):  # noqa: F811
    path = bench.root / f"line-{len(data)}"
    path.write_bytes(data)
    return str(path)


def test_a_line_longer_than_16_mib_ends_the_plugin(bench):  # noqa: F811
    plugin = bench.running()
    junk = b'{"ns":"plugins/printer/done","type":"state","val":"' + b"x" * (16 * MIB)
    bench.send(("plugins/printer/do", "EVENT", {"raw": raw_path(bench, junk), "tag": 99}))
    assert wait_for(lambda: plugin.status.startswith("failed"), LONG), plugin.status
    assert plugin.status == "failed(protocol: line too long)"


def test_a_line_of_16_mib_is_read(bench):  # noqa: F811
    plugin = bench.running()
    head = (b'{"ns":"plugins/printer/secret","type":"state","src":"","ts":0,"scope":"auto",'
            b'"seq":0,"val":"')
    line = head + b"x" * (16 * MIB - len(head) - 2) + b'"}'
    assert len(line) == 16 * MIB
    bench.do(raw=[line + b"\n"])                 # refused, as undeclared, and it runs on
    assert plugin.status == "running"
    assert plugin.refused_frames == ["plugins/printer/secret:STATE"]
    assert json.loads(line)["ns"] == "plugins/printer/secret"
