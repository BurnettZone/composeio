"""Regression test from an independent review: the composeio side of the move
(REQ-PEER-REEXPORT-IN-COMPOSEIO, the tick helpers' re-export, REQ-PEER-CAN-ADAPTER-FAMILY-STAYS).
Every name composeio.peer exported before the move is still there, and each moved name and
submodule is the composebus object itself."""

from __future__ import annotations

import os

#: composeio.peer.__all__ at c83b930, the last commit before the move, read from
#: `git show c83b930:python/composeio/peer/__init__.py`. Test data, not a claim about this tree.
PEER_ALL_C83B930 = [
    "TransportContract", "TransportProfile", "QoS", "Directionality", "FarSide",
    "PeerHub", "PeerLink", "CriticalAckOrigin", "CriticalAcker", "ActuationGuard",
    "is_relayed", "Resolution",
    "CanIdRegistry", "MappingMiss", "admits", "fragment", "Reassembler",
    "MockCanBus", "MockCanNode", "MockCanEcu", "CanBridge",
    "CanReader", "SocketCanReader", "MockCanReader", "open_can", "parse_can_frame",
    "pack_can_frame", "make_can_id", "CAN_EFF_FLAG", "CAN_RTR_FLAG", "CAN_ERR_FLAG",
    "CAN_EFF_MASK", "CAN_SFF_MASK", "DecoderMap", "SignalEntry", "DecoderMapError",
    "CanIngest", "extract_bits", "raw_namespace",
]


def test_composeio_peer_reexports_are_the_composebus_objects():
    import importlib

    import composebus.peer as BP
    import composebus.peer.provenance as BPP
    import composebus.tick as BT
    import composeio.peer as CP
    old = PEER_ALL_C83B930
    missing = [n for n in old if not hasattr(CP, n)]
    assert missing == []
    moved = {"PeerHub", "PeerLink", "CriticalAckOrigin", "CriticalAcker", "ActuationGuard",
             "Resolution"}
    for n in moved & set(old):
        assert getattr(CP, n) is getattr(BP, n), n
    import composebus.transport as BTR
    assert CP.is_relayed is BTR.is_relayed
    for sub in ("hub", "link", "frame", "buffer", "mirror", "critical", "provenance"):
        assert importlib.import_module(f"composeio.peer.{sub}") is \
            importlib.import_module(f"composebus.peer.{sub}"), sub
    assert not hasattr(BPP.ActuationGuard, "opt_in")
    import composeio.source_bus as SB
    for n in ("guarded_tick", "park", "start_tick_thread"):
        assert getattr(SB, n) is getattr(BT, n), n
    # the CAN family stays in composeio.peer and sees the same provenance
    import composeio.peer.canbridge as CB
    assert CB.P is BPP or getattr(CB, "P", None) is importlib.import_module("composeio.peer.provenance")
    for fam in ("canbridge", "canmap", "frag", "socketcan", "mockcan", "candecode"):
        m = importlib.import_module(f"composeio.peer.{fam}")
        assert m.__file__.replace(os.sep, "/").endswith(f"python/composeio/peer/{fam}.py"), m.__file__
