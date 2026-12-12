"""Acceptance tests, CMP-PEER-TRANSPORT: the handshake, the declaration, the session failures and
the package's imports.

Covers REQ-PEER-LINK-DECLARATION, REQ-PEER-VERSION-IN-HANDSHAKE, REQ-PEER-HUB-SESSION-PEER-ID,
REQ-PEER-INGRESS-GW (the malformed envelope), REQ-PEER-SESSION-FAILURE-COUNT,
REQ-PEER-MODULE-HOME and REQ-PEER-TESTS-MOVE-AND-ADAPT. Scenario ids are quoted in each
docstring. Wire peers written by hand (RawEdge, RawHub) stand in only for frames a real hub or
link never sends.
"""

from __future__ import annotations

import ast
import logging
import os
import pathlib
import subprocess
import sys
import time

import pytest

from composebus.transport import BusMessage, MessageType
from composebus.transport_contract import FarSide, TransportProfile

from peer_support import (COMPOSEBUS_VERSION, VERSION_KEY, Actuator, RawEdge, RawHub,
                          Tape, mention, state, wait_until)

#: python/composebus, the package root the subprocess checks import from.
COMPOSEBUS_ROOT = pathlib.Path(__file__).resolve().parents[2]
THIS_FOLDER = pathlib.Path(__file__).resolve().parent


def test_scen_declaration_reads_back(lab, link_peer_json):
    """SCEN-PEER-DECLARATION-READS-BACK: a PeerHub and a PeerLink built with defaults carry the
    three knobs of TransportProfile.bridge(FarSide.FULL_PEER) and the LINK-PEER-JSON declaration
    (max_hold_s 60 by default). replays_after_outage holds event and not state.

    UNTESTABLE-AS-WRITTEN: the scenario sets the PeerLink's event age limit to 120 s and expects
    max_hold_s 120. The view names the age limit's constructor parameter nowhere, so that
    clause cannot be set up; the default-60 clauses are tested."""
    master, hub = lab.master()
    edge, link = lab.edge(hub.port, ["jumpdrive/*"])
    bridge = TransportProfile.bridge(far_side=FarSide.FULL_PEER)

    for transport in (hub, link):
        profile = transport.profile
        assert profile.qos == bridge.qos
        assert profile.directionality == bridge.directionality
        assert profile.far_side == bridge.far_side
        decl = profile.link
        for field, value in link_peer_json.items():
            assert getattr(decl, field) == value, field
        assert decl.max_hold_s == 60
        assert decl.guarantees("replays_after_outage", "event") is True
        assert decl.guarantees("replays_after_outage", "state") is False


def test_scen_hub_meets_0_1_5_edge(lab):
    """SCEN-PEER-HUB-MEETS-0-1-5-EDGE: a 0.1.6 hub refuses an edge whose hello carries 0.1.5 with
    reason peer-version-mismatch and both versions. version_refused is 1, last_version_refusal
    holds the reason and both versions, and no session completes."""
    master, hub = lab.master()
    edge = RawEdge(hub.port, {"ch": "hello", "token": "", "subs": ["jumpdrive/*"],
                              "peer_id": "old-edge", VERSION_KEY: "0.1.5"})
    try:
        frames = edge.read_for(2.0)
    finally:
        edge.close()

    rejects = [f for f in frames if f.get("ch") == "hello_reject"]
    assert rejects and rejects[0].get("reason") == "peer-version-mismatch"
    assert hub.version_refused == 1
    assert mention(hub.last_version_refusal, "peer-version-mismatch", COMPOSEBUS_VERSION, "0.1.5")
    assert hub.session_count == 0


def test_scen_meets_0_1_5_peer(lab):
    """SCEN-PEER-MEETS-0-1-5-PEER: a 0.1.6 edge refuses a hub whose hello_ok carries no version,
    with reason peer-version-mismatch and the versions 0.1.6 and unknown. version_refused is 1,
    no session completes, and the hub receives neither an evt frame nor a state frame."""
    def hello_ok_without_version(hello):
        return [{"ch": "hello_ok", "index": {}}]

    raw = RawHub(hello_ok_without_version)
    try:
        edge, link = lab.edge(raw.port, ["jumpdrive/*"],
                              link_kw={"up_patterns": ["jumpdrive/*"], "auto_reconnect": False},
                              wait=False)
        assert wait_until(lambda: link.version_refused == 1, timeout=8.0)
        assert link.is_connected is False
        assert mention(link.last_version_refusal, "peer-version-mismatch",
                       COMPOSEBUS_VERSION, "unknown")

        edge.publish_event("jumpdrive/alert", "x", data={}, source="panel")
        edge.forward(state("jumpdrive/s1", "v", source="panel", gw="br1"), "jumpdrive/s1")
        time.sleep(1.0)
        sent = [f for f in raw.received if f.get("ch") in ("evt", "state", "write", "crit")]
        assert sent == []
        assert link.version_refused == 1
    finally:
        raw.close()


def test_scen_hub_second_session_with_a_live_peer_id(lab):
    """SCEN-PEER-HUB-SECOND-SESSION-WITH-A-LIVE-PEER-ID: a second edge that claims a live
    session's peer_id is refused peer-id-in-use and the first session is unaffected. The first
    edge's write arrives as hub:edge-a and fires. A PeerLink or PeerHub whose peer_id contains
    ':' raises ValueError that names the id."""
    from composebus.peer.provenance import ActuationGuard
    from composebus.peer.hub import PeerHub
    from composebus.peer.link import PeerLink

    master, hub = lab.master(hub_kw={"actuation_allow": {"edge-a": ["jumpdrive/*"]}})
    guard = ActuationGuard(master)
    act = Actuator()
    guard.protect("jumpdrive/relay", act)
    tape = Tape(master)
    edge_a_bus, edge_a = lab.edge(hub.port, ["jumpdrive/*"], link_kw={"peer_id": "edge-a"},
                                  bus_id="edge-a")
    assert wait_until(lambda: edge_a.is_connected)

    second_bus, second = lab.edge(hub.port, ["jumpdrive/*"],
                                  link_kw={"peer_id": "edge-a", "auto_reconnect": False},
                                  bus_id="edge-a-second", wait=False)
    assert second.is_connected is False
    raw = RawEdge(hub.port, {"ch": "hello", "token": "", "subs": ["jumpdrive/*"],
                             "peer_id": "edge-a", VERSION_KEY: COMPOSEBUS_VERSION})
    try:
        frames = raw.read_for(1.5)
    finally:
        raw.close()
    rejects = [f for f in frames if f.get("ch") == "hello_reject"]
    assert rejects and rejects[0].get("reason") == "peer-id-in-use"
    assert hub.session_count == 1
    assert edge_a.is_connected is True

    edge_a_bus.publish_state("jumpdrive/relay", "on", source="panel")
    assert wait_until(lambda: act.values == ["on"])
    assert [m.arrived_via for m in tape.arrivals("jumpdrive/relay")] == ["hub:edge-a"]

    with pytest.raises(ValueError, match="edge:a"):
        PeerLink("127.0.0.1", hub.port, [], peer_id="edge:a")
    with pytest.raises(ValueError, match="hub:1"):
        PeerHub(peer_id="hub:1")
    assert hub.session_count == 1


def test_scen_ingress_of_a_malformed_envelope(lab):
    """SCEN-PEER-INGRESS-OF-A-MALFORMED-ENVELOPE: a state frame whose envelope carries gw
    "123456789" (nine characters) is dropped on arrival, delivers nothing to the edge bus, and
    raises malformed by 1."""
    from composebus.peer.link import PeerLink

    def hello_ok_then_bad_state(hello):
        env = BusMessage(namespace="jumpdrive/s1", type=MessageType.STATE, value="x",
                         source="hub").to_json()
        env["gw"] = "123456789"
        return [{"ch": "hello_ok", "index": {}, VERSION_KEY: COMPOSEBUS_VERSION},
                {"ch": "state", **env}]

    raw = RawHub(hello_ok_then_bad_state)
    try:
        bus = lab.bus("edge")
        link = PeerLink("127.0.0.1", raw.port, ["jumpdrive/*"], peer_id="edge",
                        backoff_initial=0.05, auto_reconnect=False)
        tape = Tape(bus)  # attached before the link can deliver anything
        bus.attach_connector(link, "global")
        bus.start(announce_time=False)
        assert link.wait_ready(5.0)
        assert wait_until(lambda: link.malformed == 1, timeout=8.0)
        time.sleep(0.3)
        assert [m for m in tape.snapshot() if m.namespace == "jumpdrive/s1"] == []
        assert link.malformed == 1
    finally:
        raw.close()


def test_scen_session_failure_in_one_of_two_sessions(lab, monkeypatch, caplog):
    """SCEN-PEER-SESSION-FAILURE-IN-ONE-OF-TWO-SESSIONS: the hub's handling of the next frame from
    edge1 raises once. No exception reaches the test, one failure is logged, session_failures is
    1, the hub stays connected, and edge2's value reaches the hub's bus.

    The hook is a one-shot replacement of the hub's frame dispatch (`_dispatch_incoming`), which
    is the call the session makes for each state frame. The view names no hook for this."""
    master, hub = lab.master()
    e1_bus, e1 = lab.edge(hub.port, ["jumpdrive/s1"], link_kw={"peer_id": "edge1"},
                          bus_id="edge1")
    e2_bus, e2 = lab.edge(hub.port, ["jumpdrive/s1"], link_kw={"peer_id": "edge2"},
                          bus_id="edge2")
    assert wait_until(lambda: e1.is_connected and e2.is_connected and hub.session_count == 2)

    real_dispatch = hub._dispatch_incoming
    fired = {"done": False}

    def failing_once(frame):
        if not fired["done"]:
            fired["done"] = True
            raise RuntimeError("injected once for the failure test")
        return real_dispatch(frame)

    monkeypatch.setattr(hub, "_dispatch_incoming", failing_once)
    with caplog.at_level(logging.DEBUG):
        e1_bus.publish_state("jumpdrive/s1", "x1", source="edge1")
        assert wait_until(lambda: fired["done"])
        assert wait_until(lambda: any(r.exc_info and r.exc_info[0] is RuntimeError
                                      for r in caplog.records))
    logged = [r for r in caplog.records if r.exc_info and r.exc_info[0] is RuntimeError]
    assert len(logged) == 1
    assert hub.session_failures == 1
    assert hub.is_connected is True

    e2_bus.publish_state("jumpdrive/s1", "v2", source="edge2")
    assert wait_until(lambda: master.get_state("jumpdrive/s1") == "v2")


_BLOCK_COMPOSEIO = (
    "import sys\n"
    "class _BlockComposeio:\n"
    "    def find_spec(self, name, path=None, target=None):\n"
    "        if name == 'composeio' or name.startswith('composeio.'):\n"
    "            raise ImportError('composeio is blocked for this check')\n"
    "        return None\n"
    "sys.meta_path.insert(0, _BlockComposeio())\n"
)


def _run_python(code, timeout=600):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(COMPOSEBUS_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["COMPOSEIO_OVERLAY_ENV"] = "none"
    return subprocess.run([sys.executable, "-c", code], cwd=str(COMPOSEBUS_ROOT), env=env,
                          capture_output=True, text=True, timeout=timeout)


def _composeio_import_statements(package):
    """(file, line, module) for each import statement of composeio, at any depth of any module
    under `package`: a soft import (inside try/except ImportError) counts as much as a hard one."""
    hits = []
    for path in sorted(package.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            hits += [(path.name, node.lineno, name) for name in names
                     if name == "composeio" or name.startswith("composeio.")]
    return hits


def test_scen_import_with_composeio_absent():
    """SCEN-PEER-IMPORT-WITH-COMPOSEIO-ABSENT: with composeio blocked from import, composebus.peer
    and its tick helpers define every name the statement lists, and no composeio module is
    imported. A static scan finds no import statement of composeio, soft or hard, anywhere in the
    composebus package (a soft import would pass the run above silently)."""
    code = _BLOCK_COMPOSEIO + (
        "import importlib\n"
        "checks = [\n"
        "    ('composebus.peer.hub', 'PeerHub'),\n"
        "    ('composebus.peer.link', 'PeerLink'),\n"
        "    ('composebus.peer.mirror', 'MirrorIndex'),\n"
        "    ('composebus.peer.mirror', 'Resolution'),\n"
        "    ('composebus.peer.critical', 'CriticalAckOrigin'),\n"
        "    ('composebus.peer.critical', 'CriticalAcker'),\n"
        "    ('composebus.peer.provenance', 'ActuationGuard'),\n"
        "    ('composebus.peer.provenance', 'Consent'),\n"
        "    ('composebus.tick', 'guarded_tick'),\n"
        "    ('composebus.tick', 'start_tick_thread'),\n"
        "    ('composebus.tick', 'park'),\n"
        "    ('composebus.transport', 'is_relayed'),\n"
        "]\n"
        "for module_name, name in checks:\n"
        "    getattr(importlib.import_module(module_name), name)\n"
        "for module_name in ('composebus.peer.frame', 'composebus.peer.buffer'):\n"
        "    importlib.import_module(module_name)\n"
        "leaked = sorted(m for m in sys.modules if m == 'composeio' or m.startswith('composeio.'))\n"
        "if leaked:\n"
        "    print('LEAKED', leaked)\n"
        "    raise SystemExit(1)\n"
        "print('OK')\n"
    )
    result = _run_python(code, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:] + result.stdout[-500:]
    assert "OK" in result.stdout
    package = COMPOSEBUS_ROOT / "composebus"
    assert len(list(package.rglob("*.py"))) > 10       # the scan read the package
    assert _composeio_import_statements(package) == []


def test_scen_moved_tests_pass_alone(tmp_path):
    """SCEN-PEER-MOVED-TESTS-PASS-ALONE: with composeio not importable, the moved test files of
    this lane run and every test passes.

    UNTESTABLE-AS-WRITTEN: the clause about the diff of each moved file against composeio
    8b41951, and the commit message that names each change, exist only after lane B's build and
    outside the test folders of this lane. This test checks the first clause: the lane's own
    tests, run with composeio blocked, all pass. It runs this folder with this test deselected,
    so it does not recurse."""
    code = _BLOCK_COMPOSEIO + (
        "import pytest\n"
        f"raise SystemExit(pytest.main(['-q', '-p', 'no:cacheprovider', "
        f"'--basetemp={str(tmp_path / 'nested')}', "
        f"'-k', 'not test_scen_moved_tests_pass_alone', {str(THIS_FOLDER)!r}]))\n"
    )
    result = _run_python(code, timeout=900)
    assert result.returncode == 0, (result.stdout[-3000:] + result.stderr[-1000:])
