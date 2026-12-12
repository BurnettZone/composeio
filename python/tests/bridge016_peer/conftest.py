"""Fixtures for the CMP-PEER-TRANSPORT acceptance tests that need composeio (composebus 0.1.6,
lane B): the CAN adapters, and the composeio.peer re-exports.

The name list below is composeio.peer.__all__ at composeio 8b41951, the commit the view names,
read from `git show 8b41951:python/composeio/peer/__init__.py` (the list holds no is_relayed,
which 8b41951 did not export from composeio.peer). It is test data, not a claim about this tree.
"""

import os

os.environ["COMPOSEIO_OVERLAY_ENV"] = "none"  # no test reads a developer's live host overlay

import pytest


@pytest.fixture
def peer_all_8b41951():
    """composeio.peer.__all__ at composeio 8b41951."""
    return [
        "TransportContract", "TransportProfile", "QoS", "Directionality", "FarSide",
        "PeerHub", "PeerLink", "CriticalAckOrigin", "CriticalAcker", "ActuationGuard",
        "Resolution",
        "CanIdRegistry", "MappingMiss", "admits", "fragment", "Reassembler",
        "MockCanBus", "MockCanNode", "MockCanEcu", "CanBridge",
        "CanReader", "SocketCanReader", "MockCanReader", "open_can", "parse_can_frame",
        "pack_can_frame", "make_can_id", "CAN_EFF_FLAG", "CAN_RTR_FLAG", "CAN_ERR_FLAG",
        "CAN_EFF_MASK", "CAN_SFF_MASK", "DecoderMap", "SignalEntry", "DecoderMapError",
        "CanIngest", "extract_bits", "raw_namespace",
    ]
