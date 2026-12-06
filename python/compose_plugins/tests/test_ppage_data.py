"""A plug-in is told the folder that is its own (PPAGE-R-DATA)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from ppage_helpers import (  # noqa: F401 - desk is a fixture
    DOMAIN, LEVELS, UI, HostOfToday, command_line, desk, environment,
)
from wave2_helpers import fixture_copy, pongs

KEYS = {"0.6": {"contract": "0.6"}, "0.5": {"contract": "0.5"},
        "0.6-ui": {"contract": "0.6", "ui": UI}}


class FolderHost(HostOfToday):
    """A host that keeps the folders at another place; ``relative``: and says it shortly."""

    __test__ = False

    def __init__(self, root, level, relative=False):
        super().__init__(root, level)
        self.relative = relative

    def data_dir(self, domain):
        full = self.state_root.parent / "elsewhere" / f"of-{domain}"
        return Path(os.path.relpath(full)) if self.relative else full


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("keys", KEYS)
def test_data_dir(desk, keys, level):  # noqa: F811
    """There in ``start``, and the same after a restart, an update, a disable and enable."""
    d = desk(level=level)
    want = str(d.host.data_dir(DOMAIN))
    d.install(d.source(**KEYS[keys]))
    first = d.enable()
    assert "data_dir" in first, "it isn't there in `start`"
    assert first["data_dir"] == want and os.path.isabs(want)
    d.again()
    assert d.pm.resume(DOMAIN) == "running"
    d.update(d.source(version="1.1.0", **KEYS[keys]))
    d.disable()
    d.enable()
    assert [s["data_dir"] for s in d.starts()] == [want] * 4
    assert not [s for s in d.starts() if s["folder_there"]], "the library made the folder"
    assert not os.path.exists(want)


@pytest.mark.parametrize("level", LEVELS)
def test_data_dir_is_what_the_host_says_for_each(desk, level):  # noqa: F811
    d = desk(level=level, host=FolderHost)
    for domain in (DOMAIN, "other_page"):
        d.install(d.source(domain=domain), domain)
        got = d.enable(domain)
        assert got.get("data_dir") == str(d.root / "elsewhere" / f"of-{domain}")


@pytest.mark.parametrize("level", LEVELS)
def test_data_dir_is_the_full_path(desk, level):  # noqa: F811
    d = desk(level=level, host=FolderHost, relative=True)
    assert not d.host.data_dir(DOMAIN).is_absolute()
    d.install(d.source())
    got = d.enable().get("data_dir")
    assert isinstance(got, str) and os.path.isabs(got)
    assert Path(got).resolve() == (d.root / "elsewhere" / f"of-{DOMAIN}").resolve()


def test_data_dir_comes_over_the_link(desk):  # noqa: F811
    """Neither the command line nor the environment of the child has it."""
    d = desk(host=FolderHost)
    d.install(d.source(ui=UI))
    folder = d.enable().get("data_dir")
    assert folder == str(d.host.data_dir(DOMAIN))
    pid = d.pm.running(DOMAIN).pid
    assert "compose_plugins._child" in command_line(pid) and "PATH=" in environment(pid)
    assert folder not in command_line(pid) and folder not in environment(pid)


@pytest.mark.parametrize("level", LEVELS)
def test_data_dir_and_a_plugin_that_does_not_know_it(desk, tmp_path, level):  # noqa: F811
    """Green before the build too: it stays, to show that a plug-in of today runs on."""
    d = desk(level=level)
    src = fixture_copy(tmp_path, "v1")
    assert "data_dir" not in (src / "hello_world" / "plugin.py").read_text()
    prompt = d.pm.prepare_install(src)
    d.pm.install(src, consented_sha256=prompt.manifest_sha256, operator="op", accepted=True)
    assert d.pm.enable("hello_world", operator="op") == "running"
    assert len(pongs(d.host.bus())) == 1
