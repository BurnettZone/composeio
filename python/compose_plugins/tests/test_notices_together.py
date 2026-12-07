"""Both halves of 0.6 at once: an Emitter in one plug-in, a Collector in another, each in its own
process, and between them a real PluginManager and its bus. Nothing here is made by hand: the
Emitter makes the frames, the consent lets them through, and the Collector tells them."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from compose_plugins.errors import ManifestRefused

from phost_helpers import LOGGER, LONG, desk, manifest, read_lines  # noqa: F401 - desk: a fixture
from wave2_helpers import wait_for

HEAD = '''\
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel

from composebus.plugin import ComposePlugin
from compose_plugins.peers import Collector, Emitter, FileStore, Item, State, format_line

DO = "plugins/@/do"


class Base(ComposePlugin):
    name = "@"
    publishes = []
    subscribes = [DO]
    bus_types: ClassVar[dict] = {DO: "EVENT"}

    def start(self, bus):
        self.peer = self.make(bus)
        bus.subscribe_events(DO, lambda ns, kind, data: self.do(data))
        self.peer.start()

    def stop(self):
        self.peer.stop()
'''

SENDER = HEAD + '''

class Letters(Emitter):
    """All that is in a file: the fragment's word is the kind."""
    period_s = 0.2

    def __init__(self, bus, kind, source):
        self.name = self.kind = kind
        self.source = Path(source)
        super().__init__(bus)

    def audiences(self):
        return ["operator", "agent-a"]

    def snapshot(self, audience):
        letters = json.loads(self.source.read_text())
        return State(tuple(Item(i, since=datetime.fromisoformat(since), when="now")
                           for i, since in letters), f"{len(letters)} {self.kind}")


class P(Base):
    class Config(BaseModel):
        kind: str = ""
        file: str = ""

    def make(self, bus):
        return Letters(bus, self.config.kind, self.config.file)

    def do(self, data):
        os._exit(3)                              # a crash: no goodbye
'''

READER = HEAD + '''

class Pager(Collector):
    accepts = ("notice/*",)                      # the host passes on less
    expects = ("mail",)
    tick_s = 0.05
    busy = False

    def __init__(self, bus, plugin):
        self.out = plugin.config.file
        folder = Path(plugin.data_dir)           # from the host, and the same at each start
        folder.mkdir(parents=True, exist_ok=True)
        super().__init__(bus, store=FileStore(folder / "told.json"))

    def note(self, *line):
        with open(self.out, "a") as file:
            file.write(json.dumps(line) + "\\n")

    def deliver(self, digest):
        if self.busy:
            return False                         # in the middle of something: not now
        took = self.confirmed(digest.ticket)
        self.note("told", digest.audience, format_line(digest, tz=timezone.utc),
                  {kind: list(ids) for kind, ids in digest.tells.items()}, took)
        return True


class P(Base):
    class Config(BaseModel):
        kind: str = ""
        file: str = ""

    def make(self, bus):
        return Pager(bus, self)

    def do(self, data):
        if "busy" in data:
            self.peer.busy = data["busy"]
        view = self.peer.view("operator")
        mail = view.conditions.get("mail")       # None before the first step
        self.peer.note("view", data["tag"], mail and mail.state,
                       format_line(view, tz=timezone.utc), self.peer.counts()["accepted"],
                       format_line(self.peer.view("agent-a")))
'''


class Office:
    """A sender of mail and a pager under one manager, and the file that holds the mail."""

    def __init__(self, made):
        self.desk, self.root, self.tags = made, made.root, 0
        self.out = self.root / "pager.out"
        self.mail = self.root / "mail.json"
        self.letters: list = []

    def start(self, domain: str, text: str, notices: dict, **config) -> None:
        """Install the plug-in with the operator's consent, and enable it."""
        self.desk.install(self.package(domain, text, notices))
        self.desk.pm.configure(domain, config, operator="op")
        assert self.desk.pm.enable(domain, operator="op") == "running"

    def package(self, domain: str, text: str, notices: dict) -> Path:
        data = manifest(domain, notices=notices)
        data["config_schema"] = {
            "properties": {n: {"default": "", "title": n.capitalize(), "type": "string"}
                           for n in ("kind", "file")}, "title": "Config", "type": "object"}
        data["bus"] = {"publishes": [],
                       "subscribes": [{"namespace": f"plugins/{domain}/do", "type": "EVENT"}]}
        top = self.root / f"src-{domain}"
        (top / domain).mkdir(parents=True)
        (top / domain / "__init__.py").write_text("")
        (top / domain / "plugin.py").write_text(text.replace("@", domain))
        (top / "manifest.json").write_text(json.dumps(data))
        return top

    def arrives(self, letter: str) -> None:
        self.letters.append([letter, datetime.now(timezone.utc).isoformat()])
        new = self.mail.with_name("mail.new")
        new.write_text(json.dumps(self.letters))
        os.replace(new, self.mail)

    def do(self, domain: str, **order) -> None:
        self.desk.host.bus().publish_event(f"plugins/{domain}/do", "do", order, source="test")

    def told(self) -> list:
        return [line[1:] for line in read_lines(self.out) if line[0] == "told"]

    def view(self, **order) -> list:
        """What the pager knows now: the state of the source, the operator's line, the number of
        frames, and the line of another agent."""
        self.tags += 1
        self.do("pager", tag=self.tags, **order)

        def answer():
            return [x[2:] for x in read_lines(self.out) if x[:2] == ["view", self.tags]]
        assert wait_for(answer, LONG), "the pager doesn't answer"
        return answer()[0]

    def until(self, state: str, line: str) -> None:
        """Wait for a state and for what the operator's line then begins with."""
        def there():
            now = self.view()
            return now[0] == state and now[1].startswith(line)
        assert wait_for(there, LONG), self.view()

    def rounds(self, count: int) -> None:
        """Let the pager hear ``count`` more frames."""
        before = self.view()[2]
        assert wait_for(lambda: self.view()[2] >= before + count, LONG)


@pytest.fixture
def office(desk):  # noqa: F811
    made = Office(desk())
    made.arrives("m1")
    made.start("pager", READER, {"subscribes": ["notice/operator/*"]}, file=str(made.out))
    made.start("postbox", SENDER, {"publishes": ["mail"]}, kind="mail", file=str(made.mail))
    return made


def test_told_once_through_an_outage_and_two_restarts(office):
    pm, first = office.desk.pm, ["operator", "1 mail", {"mail": ["m1"]}, True]
    assert wait_for(office.told, LONG)
    office.rounds(5)                             # it is repeated, and told once
    assert office.told() == [first]
    office.until("live", "1 mail")
    assert office.view()[3] == "", "the host passed on more than the consent names"

    office.view(busy=True)
    office.arrives("m2")
    office.until("live", "2 mail")
    office.do("postbox")                         # it crashes while m2 waits at the pager
    assert wait_for(lambda: pm.status("postbox").startswith("failed("), LONG)
    office.until("silent", "2 mail (as of ")
    assert office.told() == [first]
    office.view(busy=False)
    assert wait_for(lambda: len(office.told()) == 2, LONG)
    _, line, tells, took = office.told()[1]      # told though its source is gone, with its time
    assert line.startswith("2 mail (as of ") and (tells, took) == ({"mail": ["m2"]}, True)

    assert pm.resume("postbox") == "running"
    office.until("live", "2 mail")
    assert wait_for(lambda: office.view()[1] == "2 mail", LONG)      # no "as of" any more
    pm.disable("pager", operator="op")           # what it told stands in its data folder
    assert pm.enable("pager", operator="op") == "running"
    office.rounds(5)
    assert len(office.told()) == 2, "something is told again"
    office.arrives("m3")
    assert wait_for(lambda: len(office.told()) == 3, LONG)
    assert office.told()[2] == ["operator", "3 mail", {"mail": ["m3"]}, True]
    assert pm.link_counts("postbox")["publishes_refused"] == 0


def test_a_plugin_that_may_not_send_the_kind_is_refused(office, caplog):
    pm = office.desk.pm
    with pytest.raises(ManifestRefused, match='"mail" belongs to the plug-in postbox'):
        pm.prepare_install(office.package("rival", SENDER, {"publishes": ["mail"]}))
    letters = office.root / "false.json"
    letters.write_text(json.dumps([["false", "2026-12-06T18:30:00+00:00"]]))
    heard = []
    office.desk.host.bus().on_message(
        lambda m: heard.append(m.source) if m.namespace == "notice/operator/mail" else None)
    # its manifest names another kind than the one that its Emitter sends
    office.start("parcels", SENDER, {"publishes": ["parcel"]}, kind="mail", file=str(letters))
    assert wait_for(lambda: pm.link_counts("parcels")["publishes_refused"] >= 6, LONG)
    office.rounds(3)
    assert set(heard) == {"plugin:postbox"}
    assert office.told() == [["operator", "1 mail", {"mail": ["m1"]}, True]]
    assert pm.status("parcels") == "running"
    lines = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert sorted(lines) == [
        f"plug-in parcels: STATE 'notice/{who}/mail' refused: "
        'add "mail" to notices.publishes in manifest.json' for who in ("agent-a", "operator")]
