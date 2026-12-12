"""Acceptance test for the peer transport: the actuation guard's warn-once and publish-once memory
belongs to the guard instance (REQ-PEER-GUARD-REFUSAL-RECORD, REQ-PEER-GUARD-FAULT-EVENT).

No module is reloaded here: a second guard on the same bus, in the same process, starts clean,
so its first refusal of a (namespace, reason) pair is warned and published again.
"""

from __future__ import annotations

import logging

from peer_support import Actuator, TableStub, deliver_over, state


def test_scen_guard_memory_is_per_guard_instance(make_bus, caplog):
    """A first guard refuses jumpdrive/relay twice over a transport whose table is empty: one
    warning, one fault event. A second guard, built after the first is closed, refuses it once:
    a second warning and a second fault event."""
    from composebus.peer.provenance import ActuationGuard

    bus = make_bus("edge")
    can = TableStub("can", actuation_allow=())
    bus.attach_connector(can, "global")
    bus.start(announce_time=False)
    faults = []
    bus.subscribe_events("_bus/fault", lambda n, t, d: faults.append(d.get("refusal")))

    with caplog.at_level(logging.WARNING, logger="composebus.peer.provenance"):
        first = ActuationGuard(bus)
        first.protect("jumpdrive/relay", Actuator())
        deliver_over(can, state("jumpdrive/relay", "a"), "can:7")
        deliver_over(can, state("jumpdrive/relay", "b"), "can:7")
        first.close()
        second = ActuationGuard(bus)
        second.protect("jumpdrive/relay", Actuator())
        deliver_over(can, state("jumpdrive/relay", "c"), "can:7")
        second.close()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING
                and "jumpdrive/relay" in r.getMessage()]
    assert faults == ["not-allowed", "not-allowed"]
    assert len(warnings) == 2
    assert first.refused_counts == {"not-allowed": 2}
    assert second.refused_counts == {"not-allowed": 1}
