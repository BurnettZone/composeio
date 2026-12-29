"""The receiver's liveness: beats counted by seq, the node rule, the first wait, death notices,
suspensions, and the verdict of every judged name with its cause (spec 109: REQ-BCC-LIVENESS-RULE,
REQ-BCC-LIVENESS-BEAT-SEQUENCE, REQ-BCC-DEATH-NOTICE, REQ-BCC-UNHEARD-NODE, REQ-BCC-LIVENESS-CAUSE,
REQ-BCC-LIVENESS-SUSPENSION, REQ-BCC-VERDICT-STATE, REQ-BCC-VERDICT-SET, REQ-BCC-STALENESS-TIMEOUT,
REQ-BCC-NAME-NODE; the flows FLOW-BCC-LIVENESS-*).

A judged name is one declared (`declare_interval`, `declare_node`) or subscribed exactly. Every
change of a name's verdict is handed to `emit(name, fresh, verdict, cause)`, which the client puts
on its internal bus as `<ns>/_fresh`, `<ns>/_verdict` and `<ns>/_cause`.

Where the spec leaves a choice, the choice is made once, here:
* PRECEDENCE, when more than one rule condemns a name: a death notice, then the name's own
  staleness, then a silent node (SCEN-BCC-LIVENESS-SUSPENSION reads `stale` where the node is
  silent too; UNHEARD-NODE's `node_silent` at 56 s holds because the name's own timeout has not
  passed at that second).
* A name whose node was learned from `src` and has never beaten is judged by its own staleness alone.
* The receiver's own link lost (or a link probe that fails): a believed name is no longer believed,
  at once, with the cause `link-down` (`receiver_impaired` when a probe says so); silence then says
  nothing about the node. The way back to `fresh` after it has the cause `link-up`. A receiver whose
  link never came up reads a name that its first wait ends without a value as `node_silent` (a
  name with a node) or `stale` (one without), with the cause `link-down`, never `never_received`:
  it heard nothing because it could not hear.
* A name declared or subscribed after the start has its own first wait from that moment.
* A RESTARTED node: the last counted `seq` of a node is forgotten ONLY when its will (or any
  health or beat saying `online` false) is heard, and when a beat's `uptime_s` is lower than the
  last one's and at most the time since the last counted beat plus one declared interval (the
  node's, as last counted); the next beat then counts. A lower uptime over that bound is a REPLAY
  of an old beat: it is not counted and changes nothing, not even the uptime kept for the node.
  With no counted beat to measure from, a fall is a restart. A node that restarts numbers its
  messages from 1 again (REQ-BCC-SEQ). An online health of a live node changes nothing (every
  client publishes one each 60 s, REQ-BCC-HEALTH-STATE, so it would re-open the count for a node
  that never restarted); of a dead node, it is what lets the next beat revive it
  (REQ-BCC-DEATH-NOTICE). Each restart is told to `on_restart(node)` as well, so the client
  forgets the copies it remembers of that node.
* Every number that bounds a wait fits every field it is written into: an interval, a beat's
  `interval_s` or a suspension that is not finite, or is over INTERVAL_MAX_S, is refused.
"""
from __future__ import annotations

from dataclasses import dataclass

from .constants import INTERVAL_MAX_S, LIMITS
from .envelope import seq_after, staleness_timeout

FRESH, STALE, NEVER, SILENT = "fresh", "stale", "never_received", "node_silent"
NOT_YET, IMPAIRED, UNDECLARED = "not_yet_judged", "receiver_impaired", "undeclared"
STARTUP, SOURCE_SILENT, DEATH, LINK_DOWN = "startup", "source-silent", "death-notice", "link-down"
NEVER_HEARD, BEAT_RESUMED, LINK_UP, ONLINE = "never-heard", "beat-resumed", "link-up", "online"

BELIEVED = (FRESH, NOT_YET)
#: The cause on the way back to `fresh`, by the cause the name was not believed for.
RETURN_CAUSE = {LINK_DOWN: LINK_UP, DEATH: ONLINE}
#: Precedence among the rules that judge one name (lower wins).
RANK = {(SILENT, DEATH): 0, (STALE, SOURCE_SILENT): 1, (SILENT, SOURCE_SILENT): 2,
        (NOT_YET, STARTUP): 3, (FRESH, None): 4}
NODE_VERDICT = {"dead-notice": (SILENT, DEATH), "dead-silent": (SILENT, SOURCE_SILENT),
                "alive": (FRESH, None)}
#: A timer fires this long after the instant a verdict may change: a timeout is passed only once
#: strictly more than its length has gone by.
EPS = 1e-6


@dataclass
class Verdict:
    verdict: str
    cause: str | None
    suspended_until: float | None = None


@dataclass
class _Name:
    interval: float | None = None
    node: str | None = None
    learned: str | None = None
    value_t: float | None = None
    age: float | None = None
    since: float | None = None
    verdict: str = NOT_YET
    cause: str | None = STARTUP
    bad_cause: str | None = None


@dataclass
class _Node:
    last_seq: int | None = None
    uptime: float | None = None
    beat_t: float | None = None
    interval: float = LIMITS["L-HEARTBEAT-INTERVAL"]
    heard: bool = False
    dead: bool = False
    online_seen: bool = False


class Liveness:
    """`schedule(delay_s, fn)` runs `fn` later (the client's clock, under the client's lock);
    `now()` reads that clock; `probe()` is the link probe, or None. `on_restart(node)`, when set,
    is told each restart of a node."""

    on_restart = None

    def __init__(self, *, emit, schedule, now, tick_s=None, probe=None):
        self._emit, self._schedule, self._now = emit, schedule, now
        self._tick_s, self._probe = tick_s, probe
        self._names: dict[str, _Name] = {}
        self._nodes: dict[str, _Node] = {}
        self._suspended: dict[str, float] = {}
        self._started = None
        self._link_up = self._was_up = False
        self._timer = None
        self._timer_due = None

    # -- declarations ------------------------------------------------------------------------
    def declare_interval(self, name: str, seconds) -> None:
        if not bounded_interval(seconds):
            raise ValueError(f"an interval is a number of seconds above 0 and at most "
                             f"{INTERVAL_MAX_S}, not {seconds!r}")
        self._entry(name).interval = float(seconds)
        self._judge()

    def declare_node(self, name: str, node: str) -> None:
        if not isinstance(node, str) or not node:
            raise ValueError(f"a node is a client id, not {node!r}")
        self._entry(name).node = node
        self._judge()

    def track(self, name: str) -> None:
        self._entry(name)

    def _entry(self, name) -> _Name:
        entry = self._names.get(name)
        if entry is None:
            entry = self._names[name] = _Name()
            if self.running:
                entry.since = self._now()           # its own first wait, from now
                self._set(name, entry, self._rule(entry, entry.since), force=True)
        return entry

    def nodes_watched(self) -> set:
        return {n.node for n in self._names.values() if n.node} | {
            n.learned for n in self._names.values() if n.learned}

    # -- lifecycle ---------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._started is not None

    def start(self) -> None:
        self._started = self._now()
        self._nodes.clear()
        self._suspended.clear()
        self._link_up = self._was_up = False
        for name, entry in self._names.items():
            entry.value_t = entry.age = entry.learned = entry.bad_cause = None
            entry.since = self._started
            self._set(name, entry, self._rule(entry, self._started), force=True)
        if self._tick_s:
            self._schedule(self._tick_s, self._tick)
        else:
            self._arm(self._started)

    def stop(self) -> None:
        self._started = None
        self._cancel()

    def set_link(self, up: bool) -> None:
        self._link_up = up
        self._was_up = self._was_up or up
        self._judge()

    # -- what arrives ------------------------------------------------------------------------
    def on_value(self, name: str, src: str, retained: bool, age_s) -> None:
        entry = self._names.get(name)
        if entry is None or not self.running:
            return
        entry.value_t = self._now()
        entry.age = (age_s if age_s is None else max(0.0, float(age_s))) if retained else 0.0
        entry.learned = src or None
        self._judge()

    def on_beat(self, node: str, seq, interval, online=True, uptime=None) -> None:
        """A heartbeat that is not retained. Counted only when its seq advances; a fall of its
        uptime is a restart, after which the next beat counts."""
        if not self.running:
            return
        state = self._nodes.setdefault(node, _Node())
        if uptime is not None:
            if state.uptime is not None and uptime < state.uptime:
                if self._replayed(state, uptime):
                    return                          # an old beat sent again: nothing counts
                self._restarted(node, state)        # its uptime fell: a restart
            state.uptime = uptime
        if online is False:
            state.dead, state.online_seen = True, False
            self._restarted(node, state)
        elif seq_after(seq, state.last_seq):
            state.last_seq = seq
            if not state.dead or state.online_seen:
                state.dead = state.online_seen = False
                state.heard, state.beat_t, state.interval = True, self._now(), float(interval)
        self._judge()

    def on_health(self, node: str, online: bool) -> None:
        if not self.running:
            return
        state = self._nodes.setdefault(node, _Node())
        if online is False:                         # a will, or a clean stop
            state.dead, state.online_seen, state.uptime = True, False, None
            self._restarted(node, state)
        elif state.dead:                            # the next beat may revive it
            state.online_seen = True
        self._judge()

    def _replayed(self, state: _Node, uptime) -> bool:
        """A beat whose uptime fell is a restart only when the node can have booted after its last
        counted beat: an uptime of at most the time since that beat plus one declared interval.
        Over that, it is a replay of an old beat (it carries its old run's uptime)."""
        if state.beat_t is None:
            return False                            # no counted beat to measure from
        return uptime > self._now() - state.beat_t + state.interval

    def _restarted(self, node: str, state: _Node) -> None:
        """The one place a node's restart is acted on: its last counted seq is forgotten, and the
        client is told (it forgets the copies it remembers of the node)."""
        state.last_seq = None
        if self.on_restart is not None:
            self.on_restart(node)

    def suspend(self, node: str, seconds) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError(f"a suspension needs a duration in seconds, not {seconds!r}")
        if not bounded_interval(seconds):
            raise ValueError(f"a suspension lasts a number of seconds above 0 and at most "
                             f"{INTERVAL_MAX_S}, not {seconds!r}")
        self._suspended[node] = self._now() + seconds
        self._judge()

    # -- reading -----------------------------------------------------------------------------
    def verdict(self, name: str) -> Verdict:
        entry = self._names.get(name)
        if entry is None:
            return Verdict(UNDECLARED, None)
        self._judge()
        node = self._node_of(entry)
        return Verdict(entry.verdict, entry.cause, self._suspended.get(node) if node else None)

    def suspensions(self) -> dict:
        self._prune(self._now())
        return dict(self._suspended)

    # -- the rule ----------------------------------------------------------------------------
    def _node_of(self, entry: _Name):
        if entry.node:
            return entry.node
        learned = self._nodes.get(entry.learned) if entry.learned else None
        return entry.learned if learned and (learned.heard or learned.dead) else None

    def _node_state(self, node: str, now: float) -> str:
        state = self._nodes.get(node)
        if state is None or not (state.heard or state.dead):
            return "unheard"
        if state.dead:
            return "dead-notice"
        silent = now - state.beat_t > LIMITS["L-LIVENESS-MULT"] * state.interval
        return "dead-silent" if silent else "alive"

    def _wait_end(self, entry: _Name) -> float:
        node = self._nodes.get(entry.node or "")
        basis = node.interval if node and node.heard else (
            entry.interval or LIMITS["L-HEARTBEAT-INTERVAL"])
        since = entry.since if entry.since is not None else self._started
        return since + LIMITS["L-LIVENESS-FIRST-MULT"] * basis

    def _own(self, entry: _Name, now: float, waiting: bool):
        """The name's own judgement from its value: None (no value), or a (verdict, cause)."""
        if entry.value_t is None:
            return None
        if entry.age is None and waiting:
            return NOT_YET, STARTUP
        if entry.interval is None:
            return FRESH, None
        since = now - (entry.value_t - (entry.age or 0.0))
        return (STALE, SOURCE_SILENT) if since > staleness_timeout(entry.interval) else (FRESH, None)

    def _rule(self, entry: _Name, now: float):
        waiting = now < self._wait_end(entry)
        own = self._own(entry, now, waiting)
        node = self._node_of(entry)
        unheard = node is not None and self._node_state(node, now) == "unheard"
        if own is None and node is None or unheard:
            return (NOT_YET, STARTUP) if waiting else (NEVER, NEVER_HEARD)
        if node is None:
            return own
        verdicts = [own or (FRESH, None), NODE_VERDICT[self._node_state(node, now)]]
        return min(verdicts, key=lambda v: RANK.get(v, 5))

    def _overlay(self, entry: _Name, verdict):
        """The receiver's own link: while it is lost, or a probe fails, nothing is believed."""
        impaired = self._probe is not None and not self._probe()
        lost = self._was_up and not self._link_up
        if verdict[0] == NEVER and not self._was_up and not self._link_up:
            if impaired:
                return IMPAIRED, LINK_DOWN
            return (SILENT if self._node_of(entry) or entry.node else STALE), LINK_DOWN
        if not (impaired or lost) or verdict[0] in (NOT_YET, NEVER):
            return verdict
        if impaired:
            return IMPAIRED, LINK_DOWN
        if verdict[0] != FRESH:
            return verdict[0], LINK_DOWN
        if self._node_of(entry):
            return SILENT, LINK_DOWN
        return (STALE, LINK_DOWN) if entry.interval is not None else verdict

    # -- judging and emitting ----------------------------------------------------------------
    def _judge(self) -> None:
        if not self.running:
            return
        now = self._now()
        self._prune(now)
        for name, entry in self._names.items():
            node = self._node_of(entry)
            if node is not None and node in self._suspended:
                continue
            self._set(name, entry, self._overlay(entry, self._rule(entry, now)))
        if not self._tick_s:
            self._arm(now)

    def _set(self, name, entry: _Name, verdict, force=False) -> None:
        text, cause = verdict
        if text == entry.verdict and not force:
            return
        if text == FRESH and entry.verdict != FRESH and not force:
            cause = RETURN_CAUSE.get(entry.bad_cause, BEAT_RESUMED)
        entry.verdict, entry.cause = text, cause
        entry.bad_cause = None if text in BELIEVED else cause
        self._emit(name, 1.0 if text in BELIEVED else 0.0, text, cause)

    def _prune(self, now: float) -> None:
        for node in [n for n, end in self._suspended.items() if end <= now]:
            del self._suspended[node]

    def _tick(self) -> None:
        if self.running:
            self._judge()
            self._schedule(self._tick_s, self._tick)

    def _deadlines(self):
        for entry in self._names.values():
            yield self._wait_end(entry)
            if entry.value_t is not None and entry.interval is not None:
                yield entry.value_t - (entry.age or 0.0) + staleness_timeout(entry.interval)
        for state in self._nodes.values():
            if state.heard and not state.dead:
                yield state.beat_t + LIMITS["L-LIVENESS-MULT"] * state.interval
        yield from self._suspended.values()

    def _arm(self, now: float) -> None:
        future = [t for t in self._deadlines() if t > now]
        due = min(future) + EPS if future else None
        if due == self._timer_due:
            return
        self._cancel()
        if due is not None:
            self._timer_due = due
            self._timer = self._schedule(due - now, self._fire)

    def _fire(self) -> None:
        self._timer = self._timer_due = None
        self._judge()

    def _cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._timer_due = None


def bounded_interval(seconds) -> bool:
    """A number of seconds above 0 and at most INTERVAL_MAX_S: so finite (NaN and infinity fail
    the comparison), and its expiry fits MQTT 5's 4 bytes."""
    return (not isinstance(seconds, bool) and isinstance(seconds, (int, float))
            and 0 < seconds <= INTERVAL_MAX_S)
