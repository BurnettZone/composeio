"""The Intelligence session's heartbeat survives ONE exception ([CXC-SOB-TICK-SURVIVES]).

``IntelligenceSession._heartbeat_loop`` is an asyncio task, so ``park`` does not run it; it was a
loop of its own that caught only ``CancelledError``: one failed publish ended the task, with no log,
and the session stopped heartbeating for good. Each beat now goes through the shared
``guarded_tick`` (same log thinning, same ``failing`` / ``ok`` health as STATE).

Run from the repo root: PYTHONPATH=python:services python -m pytest services/composer_mcp/tests
"""

from __future__ import annotations

import asyncio

from composeio import source_bus
from composeio.bus import ComposeIOBus

from composer_mcp import intelligence

HEARTBEAT = "composer/intelligence/heartbeat"
HEALTH_SRC = "composer-mcp-heartbeat"


class FlakyHeartbeatBus(ComposeIOBus):
    """A real bus whose SECOND heartbeat publish raises, and which counts the beats."""

    def __init__(self):
        super().__init__()
        self.beats = 0

    def publish_event(self, namespace, *args, **kwargs):
        if namespace == HEARTBEAT:
            self.beats += 1
            if self.beats == 2:
                raise OSError(5, "injected: one failed heartbeat publish")
        return super().publish_event(namespace, *args, **kwargs)


def test_the_heartbeat_task_survives_one_failed_publish(monkeypatch):
    real_sleep = asyncio.sleep

    async def fast_sleep(_s):
        await real_sleep(0.01)

    monkeypatch.setattr(intelligence.asyncio, "sleep", fast_sleep)
    bus = FlakyHeartbeatBus()
    seen = []
    ns = source_bus.health_ns(HEALTH_SRC)
    source_bus.declare(bus, ns, source=HEALTH_SRC)
    bus.subscribe(ns, lambda _n, new, _old: seen.append(new))

    async def scenario():
        session = intelligence.IntelligenceSession(bus)
        await session.ensure_joined()
        for _ in range(300):
            if bus.beats >= 5:
                break
            await real_sleep(0.01)
        alive = not session._heartbeat_task.done()
        await session.leave()
        return alive

    alive = asyncio.run(scenario())
    assert bus.beats >= 5 and alive, f"the heartbeat stopped after the failure (beats: {bus.beats})"
    states = [v["state"] for v in seen]
    assert states[:2] == ["failing", "ok"], states
