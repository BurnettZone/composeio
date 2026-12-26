"""Regression test from an independent review: the REAL pre-move peer code (composeio.peer at
c83b930, the 0.1.5 peer protocol) in a separate interpreter, against the 0.1.6 hub and link over
TCP (REQ-PEER-VERSION-IN-HANDSHAKE): each side refuses the other, and nothing crosses.

The old code is taken from this repository's history (`git archive c83b930`) into a temporary
folder. Where git or that commit is not available (a shallow clone), the tests are skipped.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import textwrap
import time

import pytest

import composebus
from peer_support import Tape, wait_until

#: The last commit before the peer transport moved into composebus.
OLD_COMMIT = "c83b930"
REPO = pathlib.Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    """python/ of OLD_COMMIT (composeio and composebus only), extracted from git history."""
    try:
        subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", f"{OLD_COMMIT}^{{commit}}"],
                       check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip(f"the pre-move peer code is not available: commit {OLD_COMMIT} is not in "
                    f"this clone (or git is missing)")
    dest = tmp_path_factory.mktemp("peer-0.1.5")
    archive = subprocess.run(["git", "-C", str(REPO), "archive", OLD_COMMIT,
                              "python/composeio", "python/composebus"],
                             check=True, capture_output=True, timeout=120).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True, timeout=120)
    return str(dest / "python")


def _spawn(old, code):
    env = dict(os.environ, PYTHONPATH=f"{old}:{old}/composebus", COMPOSEIO_OVERLAY_ENV="none",
               PYTHONDONTWRITEBYTECODE="1")
    return subprocess.Popen([sys.executable, "-u", "-c", textwrap.dedent(code)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd="/")


def test_old_edge_against_new_hub_is_refused(lab, old_tree):
    master, hub = lab.master()
    tape = Tape(master)
    p = _spawn(old_tree, f"""
        import time, json, composeio.peer.link as L
        assert L.__file__.startswith({old_tree!r}), L.__file__
        from composeio.bus import ComposeIOBus
        bus = ComposeIOBus(bus_id="old-edge")
        link = L.PeerLink("127.0.0.1", {hub.port}, ["jumpdrive/*"], peer_id="old-edge",
                          backoff_initial=0.05)
        bus.attach_connector(link, "global"); bus.start(announce_time=False)
        ok = link.wait_ready(3.0)
        bus.publish_state("jumpdrive/s1", "from-old", source="panel")
        time.sleep(0.5)
        print(json.dumps({{"ready": ok, "connected": link.is_connected,
                          "auth_rejected": link.auth_rejected}}))
        bus.stop()
    """)
    out, _ = p.communicate(timeout=30)
    last = json.loads(out.strip().splitlines()[-1])
    assert last["connected"] is False and last["auth_rejected"] is True
    assert hub.version_refused >= 1
    assert tuple(hub.last_version_refusal)[1:] == ("unknown", "peer-version-mismatch", composebus.__version__)
    assert hub.session_count == 0
    assert tape.arrivals() == []


def test_new_edge_against_old_hub_is_refused(lab, old_tree):
    p = _spawn(old_tree, f"""
        import time, sys, composeio.peer.hub as H
        assert H.__file__.startswith({old_tree!r}), H.__file__
        from composeio.bus import ComposeIOBus
        bus = ComposeIOBus(bus_id="old-master")
        hub = H.PeerHub(peer_id="old-hub")
        bus.attach_connector(hub, "global"); hub.bind_bus(bus); bus.start(announce_time=False)
        bus.publish_state("jumpdrive/s1", "old-value", source="sensor")
        print("PORT", hub.port, flush=True)
        seen = []
        bus.on_message(lambda m: seen.append(m.namespace) if m.namespace.startswith("jumpdrive") else None)
        time.sleep(4)
        print("SEEN", seen, flush=True)
        bus.stop()
    """)
    port = None
    t0 = time.monotonic()
    while port is None and time.monotonic() - t0 < 15:
        line = p.stdout.readline()
        if line.startswith("PORT"):
            port = int(line.split()[1])
    assert port
    edge, link = lab.edge(port, ["jumpdrive/*"], wait=False,
                          link_kw={"backoff_initial": 0.5, "up_patterns": ["jumpdrive/*"]})
    tape = Tape(edge)
    assert wait_until(lambda: link.version_refused >= 1, timeout=5)
    edge.publish_state("jumpdrive/s1", "from-new", source="panel")
    edge.publish_event("jumpdrive/alert", "x", data={}, source="panel")
    rest, _ = p.communicate(timeout=30)
    assert link.is_connected is False
    assert tuple(link.last_version_refusal)[1:] == ("unknown", "peer-version-mismatch", composebus.__version__)
    assert link.resolve_state("jumpdrive/s1").value != "old-value"
    assert tape.arrivals() == []
    assert "SEEN []" in rest
