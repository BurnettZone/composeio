"""Nothing that a plug-in sends grows without bound in the host: a notice line too large is a bad
frame, a refused name is kept and logged cut, sixty thousand emitters behind one granted kind
leave four frames for a Collector's step; the writer's byte count falls with the STATEs that
it replaces; the last line of a child, of exactly the longest length, is read; and ``data_dir``
spares a plug-in's own value."""
from __future__ import annotations

import io
import logging
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from compose_plugins import runner as R

from phost_helpers import bench, notice, raw_line  # noqa: F401 - bench is a fixture


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.WARNING, logger="compose_plugins.runner")
    return lambda: [r.getMessage() for r in caplog.records
                    if r.name == "compose_plugins.runner"]


def padded(length: int) -> bytes:
    """A line of a notice to ``agent-a`` of kind ``mail``, of exactly *length* bytes with its
    end, made long by an unknown field of escapes (``\\u0041``: six bytes, one character), so
    that it is over the bytes of a notice and under its weight."""
    value = notice("agent-a", "mail") | {"pad": ""}
    short = raw_line("notice/agent-a/mail", "STATE", value)
    room = length - len(short)
    line = short.replace(b'"pad": ""', b'"pad": "' + b"\\u0041" * (room // 6) + b"A" * (room % 6)
                         + b'"')
    assert len(line) == length
    return line


def on_bus(bench) -> list:  # noqa: F811
    return [x[0] for x in bench.heard if x[0].startswith("notice/")]


# --------------------------------------------------------------------------- #
# A notice too large
# --------------------------------------------------------------------------- #
def test_a_notice_line_over_256_kib_is_refused_as_a_bad_frame(bench, lines):  # noqa: F811
    plugin = bench.running(notice_publishes=["mail"])
    bench.do(raw=[padded(256 * 1024 + 1)])
    assert on_bus(bench) == []
    assert plugin.counts()["publishes_refused"] == 1
    assert plugin.refused_frames == ["notice/agent-a/mail:STATE"]
    assert [x for x in lines() if "bad-frame" in x] == [
        "plug-in printer: STATE 'notice/agent-a/mail' refused: bad-frame, larger than 256 KiB"]
    bench.do(raw=[padded(256 * 1024)])           # the longest that passes
    assert on_bus(bench) == ["notice/agent-a/mail"]
    assert plugin.status == "running"


def test_a_line_that_is_no_notice_has_no_such_limit_in_bytes_but_its_weight_is_limited(
        bench):  # noqa: F811
    plugin = bench.running()
    big = raw_line("plugins/printer/done", "EVENT", {"pad": "y" * (60 * 1024), "tag": 0})
    bench.do(raw=[big])                          # 60 KiB of text: under the budget of 64 KiB
    assert [x for x in bench.heard if x[0] == "plugins/printer/done" and "pad" in x[2]]
    assert plugin.counts()["publishes_refused"] == 0
    bench.do(raw=[raw_line("plugins/printer/done", "EVENT", {"pad": "y" * (300 * 1024)}),
                  raw_line("plugins/printer/done", "EVENT", {"pad": "z", "tag": 0})])
    assert plugin.counts()["publishes_refused"] == 1 and plugin.heavy == {"prescan": 0, "exact": 1}
    assert [x for x in bench.heard if x[0] == "plugins/printer/done" and x[2].get("pad") == "z"]


# --------------------------------------------------------------------------- #
# The weight of a message: 64 KiB decoded, counted twice
# --------------------------------------------------------------------------- #
def test_a_message_over_64_kib_decoded_is_refused_by_its_count_or_by_its_weight(bench, lines):  # noqa: F811
    plugin = bench.running(notice_publishes=["mail"])
    many = raw_line("notice/agent-a/mail", "STATE", [{}] * 70_000)       # 140,000 nodes by count
    heavy = raw_line("notice/agent-a/mail", "STATE", [{}] * 1_000)       # 1,000 nodes: 88 kB
    text = raw_line("notice/agent-a/mail", "STATE", {"pad": "y" * 70_000})   # a text of 70 kB
    right = raw_line("notice/agent-a/mail", "STATE", notice("agent-a", "mail"))
    bench.do(raw=[many, heavy, text, right])
    assert on_bus(bench) == ["notice/agent-a/mail"]                      # only the right one
    assert plugin.heavy == {"prescan": 1, "exact": 2}
    assert plugin.counts()["publishes_refused"] == 3
    assert plugin.refused_frames == ["?:?", "notice/agent-a/mail:STATE", "notice/agent-a/mail:STATE"]
    assert [x for x in lines() if "too-heavy" in x or "weighs more" in x]
    assert plugin.status == "running"


def test_the_reason_of_a_control_frame_is_cut_not_weighed_but_nothing_else_of_it_is_kept(bench):  # noqa: F811
    plugin = bench.running()
    bench.do(raw=[b'{"_ctl": "degraded", "reason": "' + b"r" * 1_000_000 + b'"}\n'])
    assert plugin.status.startswith("degraded(rrr") and len(plugin.status) <= R.STATUS_SHOWN
    assert plugin.counts()["publishes_refused"] == 0
    bench.do(raw=[b'{"_ctl": "health", "x": ' + b"[{},{}," * 20_000 + b'{}]}\n'])
    assert plugin.counts()["publishes_refused"] == 1 and plugin.heavy == {"prescan": 1, "exact": 0}
    assert plugin.status.startswith("degraded(rrr")                      # the frame did nothing


# --------------------------------------------------------------------------- #
# A refused name is kept and logged cut
# --------------------------------------------------------------------------- #
def test_a_refused_name_is_kept_and_logged_cut_to_200_characters(bench, lines):  # noqa: F811
    plugin = bench.running()
    name = "x/" + "n" * (4 * 1024 * 1024)
    bench.do(raw=[raw_line(name + str(i), "EVENT", {"a": 1}) for i in range(3)])
    assert len(plugin.refused_frames) == 3
    assert all(len(one) == 200 + len(":EVENT") for one in plugin.refused_frames)
    assert plugin.refused_frames[0] == "x/" + "n" * 197 + "…:EVENT"
    logged = [x for x in lines() if "refused" in x]
    assert logged and max(len(x) for x in logged) < 400


def test_a_name_over_the_cut_and_under_the_weight_is_kept_and_logged_cut(bench, lines):  # noqa: F811
    """60,000 characters: far over the 200 that are kept, and under the 64 KiB that the weight
    lets by, so it is the cut of ``_refuse`` that holds it (4 MiB names are refused by the
    weight, before they get there). A hundred of them kept uncut would be 6 MB."""
    plugin = bench.running()
    name = "x/" + "n" * 59_990
    bench.do(raw=[raw_line(name + str(i), "EVENT", {"a": 1}) for i in range(3)])
    assert plugin.heavy == {"prescan": 0, "exact": 0}, "the weight must not be what refuses them"
    assert len(plugin.refused_frames) == 3
    assert all(len(one) == 200 + len(":EVENT") for one in plugin.refused_frames)
    assert plugin.refused_frames[0] == "x/" + "n" * 197 + "…:EVENT"
    logged = [x for x in lines() if "refused" in x]
    assert logged and max(len(x) for x in logged) < 400


def test_a_short_refused_name_is_kept_whole(bench):  # noqa: F811
    plugin = bench.running()
    name = "x/" + "n" * 198
    bench.do(raw=[raw_line(name, "EVENT", {"a": 1})])
    assert plugin.refused_frames == [name + ":EVENT"]


# --------------------------------------------------------------------------- #
# Sixty thousand emitters behind one granted kind
# --------------------------------------------------------------------------- #
def test_sixty_thousand_emitters_through_the_host_leave_four_for_a_step(bench):  # noqa: F811
    from compose_plugins.peers import Collector, MemoryStore

    class Pager(Collector):
        accepts = ("notice/*",)

        def deliver(self, digest):
            return False

    pager = Pager(bench.bus, store=MemoryStore())
    pager.start(worker=False)
    bench.running(notice_publishes={"mail"})
    lines_ = []
    for n in range(60_000):
        value = notice("operator", "mail", 0)
        value["emitter"], value["instance"] = f"e{n}", f"2026-12-06T17:03:22.123Z-{n:08x}"
        lines_.append(raw_line("notice/operator/mail", "STATE", value))
    bench.do(raw=lines_)
    pager.step(0.0, datetime.now(timezone.utc))
    assert sorted(pager.view("operator").conditions) == [f"e{n}" for n in range(59_996, 60_000)]
    assert pager.counts()["inbox-dropped"] == 59_996
    assert pager.counts()["accepted"] == 4


# --------------------------------------------------------------------------- #
# The byte count of the writer falls with the STATEs it replaces
# --------------------------------------------------------------------------- #
def test_the_byte_count_falls_when_states_are_replaced():
    host_end, child_end = socket.socketpair()
    try:
        writer = R._Writer(host_end, [], 5, 300.0, lambda reason: None)   # never started
        writer.byte_limit = 1000
        for _ in range(200):
            writer.put("s/one", b"x" * 100)       # the same STATE again and again
            writer.put(None, b"e" * 10)            # and an event
            assert writer._bytes == sum(len(one[1]) for one in writer._waits)
        assert writer.replaced > 100
        assert writer._bytes <= 5 * 100
    finally:
        host_end.close()
        child_end.close()


# --------------------------------------------------------------------------- #
# The last line of a child, of exactly LINE_MAX bytes and no end
# --------------------------------------------------------------------------- #
class Small(R.SubprocessPlugin):
    LINE_MAX = 100


def reading(data: bytes) -> "tuple[list, str]":
    plugin = Small(domain="printer", entry="printer.plugin:P", sys_path=[], config={},
                   bus=None, publishes=set(), subscribes=set(), on_status=lambda s: None)
    plugin._rfile = io.BytesIO(data)
    return list(plugin._lines()), plugin.status


def test_a_last_line_of_exactly_line_max_without_its_end_is_read():
    assert reading(b"x" * 100) == ([b"x" * 100], "stopped")


def test_a_last_line_one_longer_without_its_end_fails_the_plugin():
    got, status = reading(b"x" * 101)
    assert got == [] and status == "failed(protocol: line too long)"


def test_a_line_of_line_max_and_its_end_is_read():
    assert reading(b"x" * 100 + b"\n") == ([b"x" * 100 + b"\n"], "stopped")


# --------------------------------------------------------------------------- #
# data_dir spares a plug-in's own value
# --------------------------------------------------------------------------- #
class Own:
    def __init__(self):
        self.data_dir = Path("/own/folder")


class Unset:
    data_dir = None


@pytest.mark.parametrize("plugin, kept", [(Own(), Path("/own/folder")), (Unset(), None),
                                          (object.__new__(type("Bare", (), {})), None)],
                         ids=["own", "none", "absent"])
def test_data_dir_is_given_only_where_the_plugin_has_no_value_of_its_own(plugin, kept):
    R.give(plugin, {"data_dir": "/host/folder", "ui_home": None})
    assert plugin.data_dir == (kept or "/host/folder")
    assert plugin.ui_home is None


def test_ui_home_is_given_whatever_the_plugin_had():
    plugin = Own()
    plugin.ui_home = {"host": "1.2.3.4", "token": "old"}
    R.give(plugin, {"ui_home": {"host": "192.0.2.2", "token": "new"}})
    assert plugin.ui_home["token"] == "new"


def test_the_runner_sends_data_dir_in_given_and_the_child_spares_its_own(tmp_path):
    """The child's ``_tell`` uses the same rule."""
    from compose_plugins import _child
    plugin = Own()
    _child._tell(plugin, {"given": {"data_dir": str(tmp_path)}}, None)
    assert plugin.data_dir == Path("/own/folder")
    bare = Unset()
    _child._tell(bare, {"given": {"data_dir": str(tmp_path)}}, None)
    assert bare.data_dir == str(tmp_path)


# --------------------------------------------------------------------------- #
# A run of digits is refused before the parse
# --------------------------------------------------------------------------- #
def bare_plugin() -> "R.SubprocessPlugin":
    return R.SubprocessPlugin(domain="printer", entry="x:y", sys_path=[], config={}, bus=None,
                              publishes=set(), subscribes=set(), on_status=lambda status: None)


def test_a_line_of_integers_of_4300_digits_is_refused_before_it_is_parsed(monkeypatch):
    """A parse of a 16 MiB line of such integers holds the GIL for a quarter of a second: the
    scan refuses the line first, as a prescan, and ``json.loads`` is never called for it."""
    parsed = []
    real = R.json.loads
    monkeypatch.setattr(R.json, "loads", lambda raw, *a, **k: parsed.append(len(raw)) or real(raw, *a, **k))
    plugin = bare_plugin()
    line = b'{"ns": "x", "type": "state", "val": [' + b",".join([b"9" * 4300] * 40) + b"]}\n"
    plugin._handle_line(line)
    assert parsed == [] and plugin.heavy == {"prescan": 1, "exact": 0}
    assert plugin.counts()["publishes_refused"] == 1 and not plugin.status.startswith("failed")
    plugin._handle_line(b'{"_ctl": "health", "n": ' + b"1" * 32 + b"}\n")      # 32 digits: parsed
    assert len(parsed) == 1 and plugin.heavy == {"prescan": 1, "exact": 0}


def longest_wait(line: bytes, seconds: float = 1.0) -> float:
    """The longest that the main thread waits for 1 ms of sleep while a reader thread runs
    ``_handle_line`` on *line*, again and again (every reader of the host is a thread of its
    process, so this is how long the host's other threads wait)."""
    plugin, stop = bare_plugin(), threading.Event()

    def read():
        while not stop.is_set():
            plugin._handle_line(line)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    worst, last = 0.0, time.monotonic()
    end = last + seconds
    while time.monotonic() < end:
        time.sleep(0.001)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    stop.set()
    reader.join(30)
    return worst


def test_the_host_is_not_stalled_by_a_line_of_16_mib_of_integers_of_4300_digits():
    """Parsed, such a line holds the GIL for about 260 ms (3,800 integers of 4,300 digits: the
    count of four bytes sees 3,800 commas). Refused by the scan, the longest wait is a few
    milliseconds; the best of three runs is taken against a busy machine."""
    head = b'{"ns": "x", "type": "state", "src": "", "ts": 0, "scope": "auto", "seq": 0, "val": '
    line = head + b"[" + b",".join([b"9" * 4300] * 3800) + b"]}\n"
    assert len(line) < R.LINE_MAX
    best = min(longest_wait(line) for _ in range(3))
    assert best < 0.1, f"the host's threads waited {best * 1000:.0f} ms for a line of big integers"
