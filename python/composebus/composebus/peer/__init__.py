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

For a network you trust, and no other:

  * Nothing is encrypted, and the token crosses the network readable.
  * The token is the whole login. Who holds it can join under any ``peer_id``
    that isn't connected, with what the hub's ``actuation_allow`` allows that
    peer_id.
  * An edge that joined can read each name that the hub's bus would send the hub:
    its value at the join, then what the hub's own program publishes on it. That
    is every name but those of scope LOCAL and, when the hub is attached as global
    (the default), REMOTE. Declare the scope before the first value: what an edge
    was sent, it keeps. A critical write crosses whatever the scope of its name.
  * It can write every name on the hub's bus, one of scope LOCAL included.
  * There is no heartbeat: an edge that vanishes without closing its connection
    is noticed only when the system ends its socket.
  * What waits for a peer that is connected but has stopped reading is kept in
    memory without a limit, on either side. The memory goes on growing until that
    connection ends. What waited is dropped then, events too, and its memory is
    free for the program to use again.
  * There is no limit on the number of connections, with or without the token.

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
