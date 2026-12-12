"""composebus.peer: the peer transport between two ComposeBus hosts
(REQ-PEER-MODULE-HOME).

A pull-initiated, multiplexed, segment-crossing transport. The edge side
(``PeerLink``) always dials out and opens no listener; the master side
(``PeerHub``) listens and accepts edge sessions. One session multiplexes state,
writes, events, critical writes and their acks, the mirror index and lazy body
fetches as framed substreams (``frame``). A ``pri: critical`` write resolves at
its origin as a genuine end-to-end ack or an explicit ``_bus/fault``, never
silently (``critical``). The edge mirrors only its subscription scope and
fetches bodies lazily (``mirror``). While the link is down the rule follows the
message type: state is snapshotted, events are held and replayed marked,
commands and critical writes fail fast (``buffer``). ``ActuationGuard`` lets an
actuator be driven only by input that arrived over a route the bus's operator
declared (``provenance``).

This package imports nothing from composeio; composeio.peer re-exports it.
"""

from composebus.peer.critical import CriticalAckOrigin, CriticalAcker
from composebus.peer.hub import PeerHub
from composebus.peer.link import PeerLink
from composebus.peer.mirror import MirrorIndex, Resolution
from composebus.peer.provenance import (ActuationGuard, Consent, RefusalRecord,
                                        claim_namespace_hash, is_relayed,
                                        namespace_hash, with_gateway)

__all__ = [
    "ActuationGuard",
    "Consent",
    "CriticalAckOrigin",
    "CriticalAcker",
    "MirrorIndex",
    "PeerHub",
    "PeerLink",
    "RefusalRecord",
    "Resolution",
    "claim_namespace_hash",
    "is_relayed",
    "namespace_hash",
    "with_gateway",
]
