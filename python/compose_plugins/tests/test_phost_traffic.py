"""What a plug-in in its own process may send and read, and the log line that shows what was
refused or dropped (PHOST-R-PUBLISH, PHOST-R-HEAR, PHOST-R-LOG). Every frame, also the raw
lines of the hostile child, is made by phost_helpers."""
from __future__ import annotations

import logging

import pytest

from phost_helpers import (  # noqa: F401 - bench and desk are fixtures
    LOGGER, LONG, bench, desk, notice, notice_at, raw_line, read_lines, within,
)
from wave2_helpers import wait_for

DSD = "notice/agent-a/dsd"
ADD_DSD = ('plug-in printer: STATE \'notice/agent-a/dsd\' refused: '
           'add "dsd" to notices.publishes in manifest.json')
NOT_DECLARED = "plug-in printer: {} refused: not declared in manifest.json"


class Steady:
    """A clock that stands until the test moves it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def lines(caplog):
    """The warnings about refused and dropped messages so far."""
    caplog.set_level(logging.WARNING, logger=LOGGER)

    def read() -> list:
        texts = [r.getMessage() for r in caplog.records
                 if r.name == LOGGER and r.levelno == logging.WARNING]
        return [t for t in texts if " refused: " in t or " dropped: " in t]
    return read


def refused(plugin) -> int:
    return plugin.counts()["publishes_refused"]


def notices(bench) -> list:  # noqa: F811
    """What came onto the host's bus from plug-ins, but for their own names."""
    return [x for x in bench.heard if not x[0].startswith("plugins/")]


# --------------------------------------------------------------------------- #
# PHOST-R-PUBLISH
# --------------------------------------------------------------------------- #
#: what a child that may send "mail" may not send
BAD = [(DSD, "STATE"), ("notice/agent-a/mail", "EVENT"), ("notice/a/b/mail", "STATE"),
       ("watch/mail", "STATE"), ("notice/mail", "STATE"), ("notice/agent-a/Mail", "STATE"),
       ("notice//mail", "STATE"), ("notice/*/mail", "STATE"), ("notice/agent a/mail", "STATE"),
       ("notice/agent-a/mail/", "STATE"), ("notice/agent-a/mail\n", "STATE"),
       ("notice/-a/mail", "STATE"), (f"notice/{'a' * 65}/mail", "STATE"),
       ("notice/agent-a/mail", "LOG_ENTRY"), ("mail", "STATE"), ("_server/evil", "STATE")]


def raw_frames(pairs) -> list:
    return [raw_line(name, typ, notice_at(name)) for name, typ in pairs]


def test_undeclared_kind(bench):  # noqa: F811
    plugin = bench.running(notice_publishes=["mail"])
    good = ["notice/agent-a/mail", "notice/nobody/mail", "notice/operator/mail",
            f"notice/{'A' * 64}/mail"]
    bench.do(raw=raw_frames([(good[0], "STATE"), *BAD, *((n, "STATE") for n in good[1:])]))
    assert notices(bench) == [(name, "STATE", notice_at(name)) for name in good]
    assert refused(plugin) == len(BAD)
    assert plugin.status == "running" and plugin.is_up()
    bench.do(raw=raw_frames([(good[0], "STATE")]))          # it runs on, and sends on
    assert len(notices(bench)) == len(good) + 1


def test_undeclared_kind_without_the_key_no_notice_passes(bench):  # noqa: F811
    plugin = bench.running()
    names = ["notice/agent-a/mail", "notice/nobody/mail", "notice/operator/dsd"]
    bench.do(raw=raw_frames([(n, "STATE") for n in names]))
    assert notices(bench) == []
    assert refused(plugin) == len(names)
    assert plugin.status == "running"


# --------------------------------------------------------------------------- #
# PHOST-R-HEAR
# --------------------------------------------------------------------------- #
#: what the host puts on its bus, the first name twice with the same content
TRAFFIC = ["notice/operator/mail", "notice/operator/dsd", "notice/agent-a/mail", DSD,
           "notice/nobody/mail", "watch/mail", "notice/mail", "notice/operator/a/mail",
           "notice/operator/Mail", "elsewhere/operator/mail", "notice/operator/mail"]


def heard_by(bench, domain) -> list:  # noqa: F811
    return [tuple(x) for x in bench.got_until({"end": domain}, domain=domain)]


def states(*names) -> list:
    return [(name, "STATE", notice_at(name)) for name in names]


def publish_traffic(bench) -> None:  # noqa: F811
    bench.send(*states(*TRAFFIC), ("notice/operator/mail", "EVENT", {"not": "a notice"}))


def test_outside_the_list(bench):  # noqa: F811
    """Both children take in all that arrives at them, as one with ``accepts = ("notice/*",)``
    does, and write it down."""
    bench.running("printer", notice_subscribes=["notice/operator/*"])
    bench.running("scanner", notice_subscribes=["notice/*/mail"])
    publish_traffic(bench)
    assert heard_by(bench, "printer") == states(
        "notice/operator/mail", "notice/operator/dsd", "notice/operator/mail")
    assert heard_by(bench, "scanner") == states(
        "notice/operator/mail", "notice/agent-a/mail", "notice/nobody/mail",
        "notice/operator/mail")


def test_outside_the_list_the_other_two_forms(bench):  # noqa: F811
    bench.running("printer", notice_subscribes=["notice/*"])
    bench.running("scanner", notice_subscribes=[DSD, "notice/nobody/mail"])
    publish_traffic(bench)
    assert heard_by(bench, "printer") == states(*TRAFFIC[:5], "notice/operator/mail")
    assert heard_by(bench, "scanner") == states(DSD, "notice/nobody/mail")


def test_outside_the_list_without_the_key_nothing_comes(bench):  # noqa: F811
    bench.running("printer")
    publish_traffic(bench)
    assert heard_by(bench, "printer") == []


def test_outside_the_list_two_entries_for_one_notice_give_it_once(bench):  # noqa: F811
    bench.running("printer", notice_subscribes=["notice/operator/*", "notice/*/mail"])
    bench.send(*states("notice/operator/mail"))
    assert heard_by(bench, "printer") == states("notice/operator/mail")


def test_outside_the_list_its_own_notices_do_not_come_back(bench):  # noqa: F811
    bench.running("printer", notice_publishes=["mail"], notice_subscribes=["notice/*"])
    bench.running("scanner", notice_subscribes=["notice/*"])
    own = states("notice/operator/mail")
    bench.do(say=own)
    assert [x for x in heard_by(bench, "printer") if x[0].startswith("notice/")] == []
    assert heard_by(bench, "scanner") == own


# --------------------------------------------------------------------------- #
# PHOST-R-LOG
# --------------------------------------------------------------------------- #
def test_one_line_a_minute(bench, lines):  # noqa: F811
    steady = Steady()
    plugin = bench.running(steady=steady)
    frame = raw_line(DSD, "STATE", notice_at(DSD))
    bench.do(raw=[frame])
    assert lines() == [ADD_DSD]                             # the first at once
    bench.do(raw=[frame] * 999)
    assert lines() == [ADD_DSD], "1,000 refusals in a minute"
    steady.now += 60
    bench.do(raw=[frame])
    assert lines()[1:] == [ADD_DSD + " (999 more not logged)"]
    steady.now += 59
    bench.do(raw=[frame] * 37)
    assert len(lines()) == 2, "the next line came before 60 s"
    steady.now += 1
    bench.do(raw=[frame])
    assert lines()[2:] == [ADD_DSD + " (37 more not logged)"]
    steady.now += 60
    bench.do(raw=[frame])
    assert lines()[3:] == [ADD_DSD]                         # none was left out
    assert refused(plugin) == 1000 + 1 + 37 + 1 + 1
    assert plugin.refused_frames == [f"{DSD}:STATE"] * 100


def test_one_line_a_minute_for_10000_names(bench, lines):  # noqa: F811
    steady = Steady()
    plugin = bench.running(steady=steady)
    names = [f"notice/agent-{n}/dsd" for n in range(10_000)]
    frames = raw_frames([(name, "STATE") for name in names])
    bench.do(raw=frames)
    assert refused(plugin) == 10_000
    assert len(lines()) <= 100 and len(plugin.refused_frames) <= 100
    assert lines() == [ADD_DSD.replace(DSD, name) for name in names[:100]]
    assert plugin.refused_frames == [f"{name}:STATE" for name in names[:100]]
    steady.now += 60
    bench.do(raw=[frames[5000], frames[7]])
    assert lines()[100:] == [ADD_DSD.replace(DSD, names[7])]        # the others only count
    assert refused(plugin) == 10_002


def test_one_line_a_minute_for_what_is_not_a_notice(bench, lines):  # noqa: F811
    bench.running(steady=Steady(), notice_publishes=["mail"])
    pairs = [("plugins/printer/secret", "STATE"), ("plugins/printer/hidden", "EVENT"),
             ("watch/mail", "STATE"), ("notice/a/b/mail", "STATE"),
             ("notice/agent-a/mail", "EVENT")]
    bench.do(raw=raw_frames(pairs))
    assert lines() == [NOT_DECLARED.format(f"{typ} {name!r}") for name, typ in pairs]


def test_one_line_a_minute_for_dropped_events(bench, lines):  # noqa: F811
    steady = Steady()
    bench.jammed(steady=steady, queue_limit=10)
    line = "plug-in printer: EVENT 'plugins/printer/job' dropped: it isn't reading"
    bench.job(*({"n": n} for n in range(10)))
    assert lines() == []
    bench.job(*({"n": n} for n in range(490)))
    assert lines() == [line]
    steady.now += 60
    bench.job({"n": 0})
    assert lines()[1:] == [line + " (489 more not logged)"]


def test_one_line_a_minute_the_normal_child_hides_no_kind(bench, lines):  # noqa: F811
    """The plug-in publishes on its own bus as usual. The child passes on every STATE under
    ``notice/``, so that the host can tell; anything else undeclared it drops itself."""
    plugin = bench.running(steady=Steady(), notice_publishes=["mail"])
    bench.do(say=[*states(DSD, "notice/agent-a/mail", "notice/a/b/mail"),
                  ("plugins/printer/secret", "STATE", 1),
                  ("notice/agent-a/mail", "EVENT", {"not": "a notice"})])
    assert notices(bench) == states("notice/agent-a/mail")
    assert lines() == [ADD_DSD, NOT_DECLARED.format("STATE 'notice/a/b/mail'")]
    assert refused(plugin) == 2


# --------------------------------------------------------------------------- #
# From the manifest to the process, through the manager.
# --------------------------------------------------------------------------- #
def test_undeclared_kind_and_outside_the_list_by_the_manifest(desk, lines):  # noqa: F811
    d = desk()
    d.install(d.source(notices={"publishes": ["mail"], "subscribes": ["notice/operator/*"]}))
    out, bus, heard = d.enable(), d.host.bus(), []
    bus.on_message(lambda m: heard.append((m.namespace, m.type.name, m.value))
                   if m.source != "test" else None)
    within(LONG, lambda: [bus.publish_state(n, v, source="test")
                          for n, _, v in states("notice/agent-a/mail", "notice/operator/dsd")])
    order = {"say": states(DSD, "notice/agent-a/mail"), "tag": 1}
    within(LONG, bus.publish_event, "plugins/printer/do", "e", order, "test")
    assert wait_for(lambda: any(name.endswith("/done") for name, _, _ in heard), LONG)
    assert [x for x in heard if x[0].startswith("notice/")] == states("notice/agent-a/mail")
    assert lines() == [ADD_DSD]
    assert d.pm.link_counts("printer")["publishes_refused"] == 1
    came = [tuple(x) for x in read_lines(out) if x[0].startswith("notice/")]
    assert came == states("notice/operator/dsd")
