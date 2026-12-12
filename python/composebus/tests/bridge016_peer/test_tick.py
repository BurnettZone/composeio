"""Acceptance test for the peer transport: the tick helper of composebus.tick (REQ-PEER-TICK-HELPER).
Scenario id quoted in the docstring. The name is imported inside the body.
"""

from __future__ import annotations

import logging

import pytest


def test_scen_tick_survives_a_raise(caplog):
    """SCEN-PEER-TICK-SURVIVES-A-RAISE: a guarded tick that raises ValueError on its first two
    calls and succeeds on the third raises nothing to the caller. One traceback is logged for the
    first failure and one later line at count 2. The third call runs its body. A tick that
    raises KeyboardInterrupt propagates it.

    Not testable as the scenario is written: it says the failure count is 2. guarded_tick returns a plain
    callable and the spec gives it no read-only count (the owner publishes the count, as
    PeerLink's tick_failures). The count is checked through the log line at count 2 instead."""
    from composebus.tick import guarded_tick

    calls = {"n": 0}
    ran = []

    def tick():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise ValueError(f"tick failure {calls['n']}")
        ran.append(calls["n"])

    wrapped = guarded_tick(tick, name="tick-under-test")
    with caplog.at_level(logging.DEBUG):
        wrapped()
        wrapped()
        wrapped()

    assert ran == [3]
    logged = [r for r in caplog.records if r.levelno >= logging.WARNING]
    with_traceback = [r for r in logged if r.exc_info]
    assert len(with_traceback) == 1
    assert len(logged) == 2
    assert "2" in logged[1].getMessage()

    def interrupted():
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        guarded_tick(interrupted, name="interrupted")()
