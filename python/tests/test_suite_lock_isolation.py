"""The suite must never share a singleton lock with another process on the machine.

WHY (measured 2026-12-05/06, g16 suite-pgroup-kill).  A whole `pytest tests` run on a shared Mac died with
exit 137 (SIGKILL) at 79-94%, no summary, on main and on branches.  The cause is not a test that kills.  A
test that starts a `TerminalWidget` in this process calls `acquire_singleton_superseding("intelligence-
launcher-<id>")` ([CXC-TERM-SINGLETON]); with `$COMPOSEIO_LOCK_DIR` unset the lock file is
`<system temp>/composeio-intelligence-launcher-architect-hosted.lock`, SHARED by every process of this user.
The pid in it is this PYTEST process (the widget is hosted in-process).  A second pytest run (another builder, the
local commit hook, a worker's chunk) that reaches its own terminal test supersedes: it reads that pid, sends
SIGTERM, then SIGKILL after the grace, and kills the OTHER run's pytest.  The same call, made by a real
`transport.sh architect` launch, kills a running suite too.  Runs that do not overlap another run's terminal
tests survive, which is why the death looked random and why a lone run on a quiet host (computeengine) is never hit.

THE RULE: the suite runs with a PRIVATE lock directory (`python/tests/conftest.py` sets it before anything
imports), so a supersede inside the suite can only ever reap a holder inside the same run.
"""
from __future__ import annotations

import os
import sys
import tempfile

PUBLISHER = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir,
                         "compose_projects", "intelligence", "publisher")


def _singleton():
    p = os.path.normpath(PUBLISHER)
    if p not in sys.path:
        sys.path.insert(0, p)
    import singleton
    return singleton


def _under(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    return os.path.commonpath([path, root]) == root


def test_the_suite_has_a_private_lock_dir():
    d = os.environ.get("COMPOSEIO_LOCK_DIR")
    assert d, "COMPOSEIO_LOCK_DIR is unset: every singleton lock lands in the SHARED system temp dir"
    assert os.path.isdir(d)
    assert os.path.realpath(d) != os.path.realpath(tempfile.gettempdir()), (
        "COMPOSEIO_LOCK_DIR is the shared system temp dir itself, which is no isolation")


def test_a_superseding_lock_taken_in_the_suite_never_lands_in_the_shared_temp_dir():
    sg = _singleton()
    name = f"intelligence-launcher-lockisolation-{os.getpid()}"
    path = sg.singleton_lock_path(name)
    fh = sg.acquire_singleton_superseding(name, grace_s=0.1)
    try:
        assert fh is not None
        shared = os.path.join(tempfile.gettempdir(), f"composeio-{name}.lock")
        assert not os.path.exists(shared), (
            f"{shared} holds this pytest's pid: another run's supersede would SIGKILL this run")
        assert _under(path, os.environ["COMPOSEIO_LOCK_DIR"])
        assert open(path).read().splitlines()[0] == str(os.getpid())
    finally:
        if fh is not None:
            fh.close()
        for p in (path, os.path.join(tempfile.gettempdir(), f"composeio-{name}.lock")):
            try:
                os.unlink(p)
            except OSError:
                pass
