"""Shared helpers for a plug-in with a page: the tab, the data folder and the address at home
(PPAGE-HOST, contract 0.6).

The plug-in writes down, first thing in ``start``, what the host has given it. In its own
process it is a real child, which :class:`Desk` ends by its own number, also when the test
fails. The addresses are of the range for documentation (192.0.2.0/24): nobody listens there.
"""
from __future__ import annotations

import json
import logging
import os
import traceback
from pathlib import Path

import psutil
import pytest

from compose_plugins.consent import render_consent
from compose_plugins.host import ConsentDecision
from compose_plugins.lifecycle import PluginManager
from compose_plugins.manifest import NO_PACKAGE, validate_manifest

from conftest import empty_section
from wave2_helpers import TestHost, wait_for

#: a limit where the spec sets none: generous, because the machine may be busy
LONG = 60.0
LEVELS = ["inprocess", "subprocess"]
DOMAIN = "page_printer"
#: how each made-up token begins, so that the plug-in can look for any of them
MARK = "Xq-made-up-"
REASON = "so that you can answer from your phone"
UI = {"port_arg": "--port {port}", "ui_path": "/"}
HOME_UI = {**UI, "home_network": REASON}

# --------------------------------------------------------------------------- #
# The plug-in. "@" is its domain.
# --------------------------------------------------------------------------- #
PLUGIN = '''\
"""A plug-in for the tests: its ``start`` first writes down what the host gave it."""
import json
import os
import sys

from pydantic import BaseModel

from composebus.plugin import ComposePlugin

MARK = "-".join(["Xq", "made", "up", ""])


class P(ComposePlugin):
    class Config(BaseModel):
        out: str = ""
        fail: bool = False

    name = "@"
    publishes = []
    subscribes = []

    def start(self, bus):
        had = vars(self)
        line = {key: had[key] for key in ("data_dir", "ui_home", "ui_port") if key in had}
        line["folder_there"] = os.path.exists(str(had.get("data_dir", "")))
        line["token_in_words"] = MARK in repr([sys.orig_argv, sys.argv])
        line["token_in_environment"] = MARK in repr(dict(os.environ))
        if self.config.out:
            with open(self.config.out, "a") as fh:
                fh.write(json.dumps(line) + "\\n")
        if self.config.fail:
            raise RuntimeError("out of paper")

    def stop(self):
        pass
'''


def manifest(domain=DOMAIN, version="1.0.0", contract="0.6", **keys) -> dict:
    """The built manifest of :data:`PLUGIN`, with ``keys`` on top (``ui``, ``tab``, ...)."""
    return {
        "contract": contract, "domain": domain, "name": "Page printer", "version": version,
        "description": "A plug-in for the tests.",
        "documentation": f"https://example.invalid/{domain}", "requirements": [],
        "run": {"form": "python", "entry": f"{domain}.plugin:P"},
        "isolation_floor": "inprocess", "hosts": {"testhost": {}},
        "config_schema": {"properties": {
            "out": {"default": "", "title": "Out", "type": "string"},
            "fail": {"default": False, "title": "Fail", "type": "boolean"}},
            "title": "Config", "type": "object"},
        **keys}


def package(root: Path, data: dict) -> Path:
    """A new package directory that holds ``data`` as its manifest, and the plug-in."""
    domain = data["domain"]
    top = Path(root) / f"src-{len(list(Path(root).glob('src-*')))}-{domain}"
    (top / domain).mkdir(parents=True)
    (top / domain / "__init__.py").write_text("")
    (top / domain / "plugin.py").write_text(PLUGIN.replace("@", domain))
    (top / "manifest.json").write_text(json.dumps(data, indent=2) + "\n")
    return top


def check(data: dict):
    return validate_manifest(data, host="testhost", section_validator=empty_section,
                             package=NO_PACKAGE)


def content(data: dict, level="subprocess", **kw):
    """What the consent screen shows for a manifest."""
    return render_consent(check(data), host="testhost", runs_as=level,
                          render_host_section=lambda section: [], **kw)


def line_of(shown, grant: str) -> str:
    """The words of the one consent line with ``grant``. (The spec gives it no label.)"""
    lines = [line for line in shown.lines if line.grant == grant]
    assert len(lines) == 1, [(line.label, line.value, line.grant) for line in shown.lines]
    assert grant in shown.granted
    assert lines[0].text() in shown.text().splitlines()
    assert lines[0].value in lines[0].text()
    return lines[0].value


# --------------------------------------------------------------------------- #
# The end of a child
# --------------------------------------------------------------------------- #
def gone(proc: psutil.Process) -> bool:
    try:
        return not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def end(pid: "int | None") -> None:
    """End our own child by its number."""
    if pid is None:
        return
    try:
        proc = psutil.Process(pid)
        if proc.ppid() != os.getpid():
            return
        proc.kill()
    except psutil.NoSuchProcess:
        return
    assert wait_for(lambda: gone(proc), LONG), f"process {pid} is left"


# --------------------------------------------------------------------------- #
# Hosts
# --------------------------------------------------------------------------- #
class HostOfToday(TestHost):
    """A host written before ``ui_home``: it has only what the base class gives. Its gate
    answers ``decision``."""

    __test__ = False
    decision = "granted"

    def consent_gate(self, request):
        self.gate_calls.append(request)
        return ConsentDecision(self.decision, "op")


class HostWithoutTheMethod(HostOfToday):
    """A host that has no ``ui_home`` at all, as one that doesn't use the base class."""

    __test__ = False

    def __getattribute__(self, name):
        if name == "ui_home":
            raise AttributeError(name)
        return super().__getattribute__(name)


class HomeHost(HostOfToday):
    """A host that answers ``ui_home`` with ``home()``, and keeps each answer."""

    __test__ = False

    def __init__(self, root, level, home=lambda: None):
        super().__init__(root, level)
        self.home, self.asked, self.given = home, [], []

    def ui_home(self, domain):
        self.asked.append(domain)
        self.given.append(self.home())
        return self.given[-1]


class Addresses:
    """Another address and another token at each call, as at each start."""

    def __init__(self):
        self.tokens: "list[str]" = []

    def __call__(self) -> dict:
        n = len(self.tokens) + 1
        self.tokens.append(f"{MARK}{n:04d}-word")
        return {"host": f"192.0.2.{n}", "token": self.tokens[-1]}


# --------------------------------------------------------------------------- #
# A manager, and what an operator does with it
# --------------------------------------------------------------------------- #
class Desk:
    """A host with its manager. ``again`` is the same host after a restart."""

    def __init__(self, root: Path, level="subprocess", host=HostOfToday, **of_host):
        self.root, self.state = root, root / "state"
        self._make_host = lambda: host(self.state, level, **of_host)
        self._made: list = []
        self.statuses: list = []
        self.again()

    def again(self) -> None:
        self._end_all()
        self.host = self._make_host()
        self.host.statuses = self.statuses           # one list for all restarts
        self.pm = PluginManager(self.host)
        self._made.append(self.pm)

    def _end_all(self) -> None:
        for pm in self._made:
            for domain in pm.installs.domains():
                run = pm.running(domain)
                end(run.pid if run is not None else None)
            pm.close()
        self._made.clear()

    close = _end_all

    def source(self, **manifest_keys) -> Path:
        return package(self.root, manifest(**manifest_keys))

    def install(self, src: Path, domain=DOMAIN, **config) -> None:
        prompt = self.pm.prepare_install(src)
        self.pm.install(src, consented_sha256=prompt.manifest_sha256, operator="op",
                        accepted=True)
        self.pm.configure(domain, {"out": str(self.out(domain)), **config}, operator="op")

    def update(self, src: Path, accepted=True):
        prompt = self.pm.prepare_upgrade(src)
        self.pm.upgrade(src, consented_sha256=prompt.manifest_sha256, operator="op",
                        accepted=accepted)
        return prompt

    def enable(self, domain=DOMAIN) -> dict:
        """Start the plug-in; the result is what it had in ``start``."""
        before = len(self.starts(domain))
        assert self.pm.enable(domain, operator="op") == "running", self.pm.status(domain)
        assert len(self.starts(domain)) == before + 1
        return self.starts(domain)[-1]

    def disable(self, domain=DOMAIN) -> None:
        self.pm.disable(domain, operator="op")

    def out(self, domain=DOMAIN) -> Path:
        return self.root / f"{domain}.out"

    def starts(self, domain=DOMAIN) -> "list[dict]":
        """What the plug-in had in ``start``, one for each start so far."""
        out = self.out(domain)
        return [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []

    def is_up(self, domain=DOMAIN) -> bool:
        run = self.pm.running(domain)
        return run is not None and run.is_up()

    def kept(self) -> str:
        """All that the library has written below its state root."""
        return "\n".join(p.read_text(errors="replace") for p in sorted(self.state.rglob("*"))
                         if p.is_file() and p.suffix != ".pyc")


@pytest.fixture
def desk(tmp_path):
    """Make a Desk: ``desk(level=..., host=..., **arguments of the host)``."""
    made: list = []

    def make(**kw) -> Desk:
        made.append(Desk(tmp_path, **kw))
        return made[-1]
    try:
        yield make
    finally:
        for one in made:
            one.close()


# --------------------------------------------------------------------------- #
# The three looks for a text: log records, the child's command line, its environment
# --------------------------------------------------------------------------- #
class LogLook:
    """Every log record that is made in this process, whatever its logger, level or handler."""

    def __init__(self):
        self.records: "list[logging.LogRecord]" = []

    @staticmethod
    def words(record: logging.LogRecord) -> str:
        """The whole record: its message, its parts, what came as ``extra``, its traceback."""
        trace = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
        return "\n".join([record.getMessage(), repr(vars(record)), trace])

    def find(self, text: str) -> "list[str]":
        return [r.getMessage() for r in self.records if text in self.words(r)]


@pytest.fixture
def logs():
    look, old = LogLook(), logging.getLogRecordFactory()

    def factory(*args, **kw):
        look.records.append(old(*args, **kw))
        return look.records[-1]
    ours = [logging.getLogger()] + [
        logging.getLogger(name) for name in list(logging.root.manager.loggerDict)
        if name.startswith("compose")]
    levels = [(logger, logger.level) for logger in ours]
    for logger in ours:
        logger.setLevel(1)
    logging.setLogRecordFactory(factory)
    try:
        yield look
    finally:
        logging.setLogRecordFactory(old)
        for logger, level in levels:
            logger.setLevel(level)


def command_line(pid: int) -> str:
    return "\n".join(psutil.Process(pid).cmdline())


def environment(pid: int) -> str:
    return "\n".join(f"{k}={v}" for k, v in psutil.Process(pid).environ().items())


__all__ = ["DOMAIN", "HOME_UI", "LEVELS", "LONG", "MARK", "REASON", "UI", "Addresses", "Desk",
           "HomeHost", "HostOfToday", "HostWithoutTheMethod", "LogLook", "check",
           "command_line", "content", "desk", "end", "environment", "line_of", "logs",
           "manifest", "package"]
