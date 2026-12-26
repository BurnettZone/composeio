"""The agent's default-deny filter and the notices it sends ([REQ-DOOR-SUBSCRIBE-FILTER]).

CMP-DOOR-FILTER. The rules are STATE on the bus (`agent/<id>/rules`), applied here, at the door,
to each message as it arrives: the first rule whose pattern matches decides. `queue` puts the
match in the inbox, `notice` publishes a notice (`notice/agent-<id>/<kind>`, one emitter per kind)
within its rate (D-07), `drop` drops it. A message no rule matches is neither queued nor noticed.
The rules select only what is PUSHED to the agent; they never limit what `observe` reads.
The grammar is the Intelligence Console's escalation filter: pattern, action, rate limit.

There is no path here to a session, a terminal or a process ([REQ-DOOR-SESSION-BOUNDARY]): a
notice is a bus message, and the host that reads it decides what to do.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from collections import deque
from datetime import datetime, timezone

from composeio.agent_door.observer import matches, pattern_rule

logger = logging.getLogger("composeio.agent_door")

ACTIONS = ("queue", "notice", "drop", "remove")
NOTICE_KIND = re.compile(r"[a-z][a-z0-9_-]{0,31}")   # the notices contract's WORD
RULES_VERSION = 1
NOTICE_PERIOD_S = 60.0
WINDOW_S = 60.0


def utc_text(when: datetime | None = None) -> str:
    when = when or datetime.now(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def rule_of(pattern, action, notice_kind=None, rate_per_min=None) -> tuple[dict | None, str]:
    """(the rule as stored, "") or (None, why it is refused)."""
    why = pattern_rule(pattern)
    if why or action not in ACTIONS:
        return None, why or f"action is one of {list(ACTIONS)}"
    if action != "notice":
        extra = [n for n, v in (("notice_kind", notice_kind), ("rate_per_min", rate_per_min)) if v is not None]
        return (None, f"{extra} go only with action notice") if extra else ({"pattern": pattern, "action": action}, "")
    if not isinstance(notice_kind, str) or not NOTICE_KIND.fullmatch(notice_kind):
        return None, "a notice rule names its notice_kind: [a-z][a-z0-9_-]{0,31}"
    if rate_per_min is not None and (isinstance(rate_per_min, bool) or not isinstance(rate_per_min, int)
                                     or rate_per_min < 1):
        return None, "rate_per_min is a whole number of 1 or more"
    rule = {"pattern": pattern, "action": "notice", "notice_kind": notice_kind}
    if rate_per_min is not None:
        rule["rate_per_min"] = rate_per_min
    return rule, ""


def _is_stored_rule(rule) -> bool:
    if not isinstance(rule, dict) or rule.get("action") == "remove":
        return False
    made, _why = rule_of(rule.get("pattern"), rule.get("action"), rule.get("notice_kind"),
                         rule.get("rate_per_min"))
    return made == rule


class NoticeEmitter:
    """The one emitter of one kind: every notice of that kind leaves through it, as a frame of
    the notices contract (`notice/<audience>/<kind>`, compose-plugins 0.6.0) holding one item."""

    def __init__(self, stamp, audience: str, kind: str):
        self._stamp, self.audience, self.kind = stamp, audience, kind
        self.instance = f"{utc_text()}-{secrets.token_hex(4)}"
        self.sent = 0

    def emit(self, bus_id: str, entry: dict, coalesced: int) -> None:
        now = utc_text()
        frame = {"v": 1, "emitter": "agent-door", "instance": self.instance,
                 "audience": self.audience, "kind": self.kind, "period_s": NOTICE_PERIOD_S,
                 "status": "ok", "as_of": now, "fragment": f"1 {self.kind}"[:40], "total": 1,
                 "items": [{"id": f"{bus_id}-{entry['seq']}"[:128], "since": now, "when": "now",
                            "text": entry["topic"][:60]}],
                 "coalesced": coalesced,
                 "match": {"bus": bus_id, "topic": entry["topic"], "src": entry["src"],
                           "seq": entry["seq"]}}
        self._stamp.publish(f"notice/{self.audience}/{self.kind}", frame)
        self.sent += 1


class Filter:
    """The rules of one bus, applied to each arriving message."""

    def __init__(self, limits, inbox, stamp, audience: str, clock=time.monotonic):
        self.limits, self.inbox, self._stamp, self.audience = limits, inbox, stamp, audience
        self.clock = clock
        self.rules: list[dict] = []
        self.emitters: dict[str, NoticeEmitter] = {}
        self._sent_at: dict[str, deque] = {}
        self._pending: dict[str, int] = {}
        self.dropped_by_rate = 0

    def load(self, value) -> bool:
        """Take the rules from the state `agent/<id>/rules`; a value that isn't right is logged
        and the rules stay as they were. True when they changed."""
        rules = value.get("rules") if isinstance(value, dict) and value.get("v") == RULES_VERSION else None
        if not isinstance(rules, list) or any(not _is_stored_rule(r) for r in rules):
            logger.warning("agent rules state is not a rules list of v %s; ignored", RULES_VERSION)
            return False
        changed = rules != self.rules
        self.rules = [dict(r) for r in rules]
        return changed

    def with_rule(self, rule: dict) -> dict:
        """The rules state with `rule` set, or removed, keyed by its pattern, order kept."""
        kept = [r for r in self.rules if r["pattern"] != rule["pattern"]]
        if rule["action"] != "remove":
            at = next((i for i, r in enumerate(self.rules) if r["pattern"] == rule["pattern"]), len(kept))
            kept.insert(min(at, len(kept)), rule)
        return {"v": RULES_VERSION, "rules": kept}

    def apply(self, bus_id: str, entry: dict) -> None:
        rule = next((r for r in self.rules if matches(r["pattern"], entry["topic"])), None)
        if rule is None or rule["action"] == "drop":
            return
        if rule["action"] == "queue":
            self.inbox.add(entry)
            return
        self._notice(bus_id, rule, entry)

    def _notice(self, bus_id: str, rule: dict, entry: dict) -> None:
        key, now = rule["pattern"], self.clock()
        sent = self._sent_at.setdefault(key, deque())
        while sent and now - sent[0] >= WINDOW_S:
            sent.popleft()
        if len(sent) >= rule.get("rate_per_min", self.limits.notice_rate_per_min):
            self._pending[key] = self._pending.get(key, 0) + 1
            self.dropped_by_rate += 1
            return
        sent.append(now)
        kind = rule["notice_kind"]
        emitter = self.emitters.setdefault(kind, NoticeEmitter(self._stamp, self.audience, kind))
        emitter.emit(bus_id, entry, self._pending.pop(key, 0))

    @property
    def notices_sent(self) -> int:
        return sum(e.sent for e in self.emitters.values())
