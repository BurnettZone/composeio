"""Counters and thinned refusal lines (spec 109: IF-BCC-COUNTERS, REQ-BCC-COUNTERS,
REQ-BCC-LOG-THINNING). A refusal or a drop logs its first occurrence in full, then at most one line
per L-REFUSAL-LOG seconds per counter, written at the next refusal after that and carrying the
running total; the counter itself is exact whatever the lines."""
from __future__ import annotations

import logging

from .constants import COUNTER_NAMES, LIMITS

logger = logging.getLogger("composeio.bus_contract")


class Counters:
    def __init__(self, client_id: str, now):
        self._values = dict.fromkeys(COUNTER_NAMES, 0)
        self._client_id, self._now = client_id, now
        self._last_line: dict[str, float] = {}
        self._since_line: dict[str, int] = {}

    def __getitem__(self, name: str) -> int:
        return self._values[name]

    def snapshot(self) -> dict:
        return dict(self._values)

    def bump(self, name: str, n: int = 1, reason: str | None = None) -> None:
        self._values[name] += n
        if reason is not None:
            self._line(name, reason)

    def _line(self, name: str, reason: str) -> None:
        now, total = self._now(), self._values[name]
        last = self._last_line.get(name)
        self._since_line[name] = self._since_line.get(name, 0) + 1
        if last is None:
            logger.warning("bus_contract %s: refused %s; %s is %d",
                           self._client_id, reason, name, total)
        elif now - last >= LIMITS["L-REFUSAL-LOG"]:
            logger.warning("bus_contract %s: %d more refused as %s since the last line; total %d",
                           self._client_id, self._since_line[name], name, total)
        else:
            return
        self._last_line[name] = now
        self._since_line[name] = 0
