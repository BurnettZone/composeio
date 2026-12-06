"""The consent lines and grants of ``notices``, and an update that wants more
(PHOST-CONSENT-LINES, PHOST-R-CONSENT)."""
from __future__ import annotations

import pytest

from compose_plugins.consent import render_consent, widens
from compose_plugins.errors import ConsentDenied
from compose_plugins.manifest import NO_PACKAGE, validate_manifest

from conftest import empty_section
from phost_helpers import (  # noqa: F401 - desk is a fixture
    LONG, desk, manifest, notice_at, read_lines, within,
)
from wave2_helpers import wait_for

SENDS = ('sends "{}" notices to you and to any agent, in its own words; '
         'a notice can wake an idle agent')
INSIDE = " (it runs inside the host, which can't hold it to this)"
#: each form of an entry, and its line
READS = {
    "notice/*": "reads all notices meant for you or for any agent, with their text",
    "notice/*/mail": 'reads all "mail" notices meant for you or for any agent, with their text',
    "notice/operator/*": "reads the notices meant for you",
    "notice/operator/dsd": 'reads the "dsd" notices meant for you',
    "notice/agent-a/*": "reads the notices meant for agent-a",
    "notice/agent-a/mail": 'reads the "mail" notices meant for agent-a'}
EVERYTHING = {"publishes": ["mail", "dsd"], "subscribes": list(READS)}


def content(data: dict, level: str):
    m = validate_manifest(data, host="testhost", section_validator=empty_section,
                          package=NO_PACKAGE)
    return render_consent(m, host="testhost", runs_as=level,
                          render_host_section=lambda section: [])


def publish(kind: str) -> str:
    return f"notice.publish:{kind}"


def subscribe(entry: str) -> str:
    return f"notice.subscribe:{entry}"


# --------------------------------------------------------------------------- #
# The lines
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["subprocess", "inprocess"])
def test_consent_lines(level):
    shown = content(manifest(notices=EVERYTHING), level)
    end = INSIDE if level == "inprocess" else ""
    want = {publish(kind): SENDS.format(kind) + end for kind in EVERYTHING["publishes"]}
    want.update({subscribe(entry): text + end for entry, text in READS.items()})
    ours = [line for line in shown.lines if line.label == "notices"]
    assert {line.grant: line.value for line in ours} == want
    assert len(ours) == len(want)
    assert all(f"notices: {line.value}" in shown.text().splitlines() for line in ours)
    assert [g for g in shown.granted if g.startswith("notice")] == sorted(want)
    labels = [line.label for line in shown.lines]
    last = len(labels) - 1 - labels[::-1].index("subscribes")
    assert labels.index("notices") > last, "they stand after the `subscribes` lines"


@pytest.mark.parametrize("notices", [None, {}, {"publishes": [], "subscribes": []}], ids=repr)
def test_consent_lines_without_an_entry_there_is_none(notices):
    """None of it in a manifest with no entry. (The case without the key is also in
    test_phost_versions, for each older contract.)"""
    shown = content(manifest(notices=notices), "subprocess")
    assert "notice" not in shown.text().replace("tests of notices", "")
    assert not [g for g in shown.granted if g.startswith("notice")]


def test_consent_lines_are_what_the_gate_shows_and_the_record_keeps(desk):  # noqa: F811
    d = desk()
    d.install(d.source(notices=EVERYTHING))
    want = sorted([publish(k) for k in EVERYTHING["publishes"]] + [subscribe(e) for e in READS])
    shown = d.host.gate_calls[0].content
    assert sorted(x.grant for x in shown.lines if x.label == "notices") == want
    kept = d.pm.consent.records(domain="printer")
    assert [g for g in kept[0].granted if g.startswith("notice")] == want
    assert [g for g in d.pm.record("printer")["granted"] if g.startswith("notice")] == want


# --------------------------------------------------------------------------- #
# An update
# --------------------------------------------------------------------------- #
#: (what was agreed to, what it doesn't cover)
NOT_COVERED = [
    ("notice/operator/mail", "notice/*/mail"), ("notice/operator/mail", "notice/operator/*"),
    ("notice/operator/mail", "notice/operator/dsd"), ("notice/operator/mail", "notice/*"),
    ("notice/*/mail", "notice/*"), ("notice/*/mail", "notice/operator/*"),
    ("notice/*/mail", "notice/*/dsd"), ("notice/*/mail", "notice/operator/mail2"),
    ("notice/*/mail", "notice/operator/dsd"), ("notice/operator/*", "notice/*"),
    ("notice/operator/*", "notice/agent-a/mail"), ("notice/operator/*", "notice/agent-a/*"),
    ("notice/operator/*", "notice/*/mail"), ("notice/operator/*", "notice/operator2/mail")]
COVERED = [("notice/*", entry) for entry in READS] + [
    ("notice/*/mail", "notice/operator/mail"), ("notice/*/mail", "notice/agent-a/mail"),
    ("notice/operator/*", "notice/operator/mail"), ("notice/operator/*", "notice/operator/dsd")]


@pytest.mark.parametrize("old, new", NOT_COVERED + COVERED)
def test_update_asks_for_more_what_an_entry_covers(old, new):
    assert widens([subscribe(old)], [subscribe(new)]) is ((old, new) in NOT_COVERED)


def test_update_asks_for_more_reading_never_covers_sending():
    assert widens([subscribe("notice/*")], [publish("mail")])
    assert widens([publish("mail")], [subscribe("notice/operator/mail")])
    assert widens([publish("mail")], [publish("mail2")])


def lists(publishes=(), subscribes=()) -> dict:
    return {"publishes": list(publishes), "subscribes": list(subscribes)}


MORE = {
    "a kind": (lists(["dsd"]), lists(["dsd", "mail"]), [publish("mail")]),
    "the key": (None, lists(["mail"], ["notice/operator/*"]),
                [publish("mail"), subscribe("notice/operator/*")]),
    "any audience": (lists([], ["notice/operator/mail"]), lists([], ["notice/*/mail"]),
                     [subscribe("notice/*/mail")]),
    "everything": (lists([], ["notice/*/mail"]), lists([], ["notice/*"]),
                   [subscribe("notice/*")])}
NO_MORE = {
    "the same": (lists(["mail"], ["notice/*"]), lists(["mail"], ["notice/*"])),
    "another order": (lists(["mail", "dsd"]), lists(["dsd", "mail"])),
    "a kind less": (lists(["mail", "dsd"]), lists(["dsd"])),
    "an entry less": (lists([], ["notice/operator/*", "notice/*/dsd"]),
                      lists([], ["notice/*/dsd"])),
    "without the key": (lists(["mail"], ["notice/*"]), None),
    "from all to one kind": (lists([], ["notice/*"]), lists([], ["notice/*/mail"])),
    "from all to one audience": (lists([], ["notice/*"]), lists([], ["notice/operator/*"])),
    "from any audience to one": (lists([], ["notice/*/mail"]),
                                 lists([], ["notice/operator/mail"])),
    "from any kind to one": (lists([], ["notice/operator/*"]),
                             lists([], ["notice/operator/mail"]))}


@pytest.mark.parametrize("case", MORE)
def test_update_asks_for_more(desk, case):  # noqa: F811
    old, new, added = MORE[case]
    d = desk()
    d.install(d.source(notices=old))
    prompt = d.update(d.source(version="1.1.0", notices=new))
    assert prompt.gate and d.host.asked == ["printer"] * 2, "it passed without the gate"
    shown = d.host.gate_calls[1].content
    assert sorted(x.grant for x in shown.lines if x.added) == added
    assert list(shown.added) == added and shown.widens


@pytest.mark.parametrize("case", NO_MORE)
def test_update_asks_for_more_but_not_for_less(desk, case):  # noqa: F811
    old, new = NO_MORE[case]
    d = desk()
    d.install(d.source(notices=old))
    prompt = d.update(d.source(version="1.1.0", notices=new))
    assert not prompt.gate and d.host.asked == ["printer"], "it needed the gate"
    assert not [x for x in prompt.content.lines if x.added]
    assert d.pm.record("printer")["version"] == "1.1.0"


def passes(d, out, tag: int) -> "tuple[set, set]":
    """The notices that go through now: those of the plug-in, and those to it."""
    bus, sent, before = d.host.bus(), [], len(read_lines(out))

    def hear(m):
        if m.source != "test":
            sent.append((m.namespace, m.data))
    bus.on_message(hear)
    names = ["notice/operator/mail", "notice/operator/dsd", "notice/agent-a/mail"]
    say = [(n, "STATE", notice_at(n)) for n in names]
    within(LONG, lambda: [bus.publish_state(n, notice_at(n), source="test") for n in names])
    within(LONG, bus.publish_event, "plugins/printer/do", "e", {"say": say, "tag": tag}, "test")
    assert wait_for(lambda: ("plugins/printer/done", {"tag": tag}) in sent, LONG)
    bus.off_message(hear)
    return ({n for n, _ in sent if n.startswith("notice/")},
            {x[0] for x in read_lines(out)[before:] if x[0].startswith("notice/")})


def test_update_asks_for_more_and_a_refused_one_changes_nothing(desk):  # noqa: F811
    d = desk()
    d.install(d.source(notices=lists(["dsd"], ["notice/operator/mail"])))
    out = d.enable()
    old = ({"notice/operator/dsd"}, {"notice/operator/mail"})
    assert passes(d, out, 1) == old
    wider = d.source(version="1.1.0", notices=lists(["dsd", "mail"], ["notice/*/mail"]))
    d.host.decision = "refused"
    with pytest.raises(ConsentDenied):
        d.update(wider)
    assert passes(d, out, 2) == old
    d.pm.disable("printer", operator="op")
    d.pm.enable("printer", operator="op")        # nor does a new process get more
    assert passes(d, out, 3) == old
    d.host.decision = "granted"
    d.update(wider)
    assert passes(d, out, 4) == ({"notice/operator/dsd", "notice/operator/mail",
                                  "notice/agent-a/mail"},
                                 {"notice/operator/mail", "notice/agent-a/mail"})
