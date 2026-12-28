"""The host role of request and reply, layer 1 (contract 0.7; [SPEC:REQREP-REQUEST-REPLY],
REQ-REQREP-STAMPING "THE HOST ROLE", API-REQREP-LIBRARY ``host-role-part``).

A layer-1 host is whatever does three things for the peers it carries: it CARRIES requests
(queues each for its verb's one owner, puts it on the bus, ends it in one outcome), it WRITES
``stamped_by``, ``bus_id`` and ``reply_to`` from what it knows of the carrier and never from the
asker, and it ENFORCES who may publish on a name under ``verbs/`` and ``replies/``.
:class:`RequestHost` is that role with no child plug-in and no PluginManager, so a standalone
process (an agent's door) can be a host; ``PluginManager`` is built on it and adds the carrying of
child plug-ins.

ONE DISPATCH THREAD (``dispatch_thread``) decides and ends every request: a child's reader
thread, an in-process caller, an owner's answer, the deadlines and the exit of an owner process
each hand their work to it, and every outcome is decided and every future resolved there. It
writes to no pipe and calls no owner's ``handle``: the writer threads and the owners' own threads
do that. It is started on first use.

LOCK ORDER (0.7). Of this package's locks, only a plug-in's lock (``lifecycle._DomainLock``) is
ever held while its holder waits for the dispatch thread: for a hand-off it waits to see run, for
room in the full hand-off queue, or for whatever the code it calls under the lock (a host
callback, a plug-in's ``start`` or ``stop``) waits for. The dispatch thread never waits for a
plug-in lock that another thread holds: the call is refused (``DispatchThreadRefused``). Every
other lock of the package is held only to change or read memory or a file (and to start a thread
once): its holder waits for no other thread, so a thread that waits for it waits for nobody who
waits back. In particular a caller that finds the hand-off queue full waits for room with no lock
of this host held. So no lock of this package is held in a wait that the dispatch thread waits on,
and the one case where a thread of this package waits for the dispatch thread while that thread
waits for it is BOUNDED: the dispatch thread itself runs a lifecycle call of a plug-in in its own
process (a hook, a done-callback or a subscriber enables or disables it while its lock is free)
while the hand-off queue is full. The child's reader or writer then waits for room that only the
dispatch thread can make, while that thread waits for the child's start handshake, up to the start
bound (15 s; the plug-in then ends ``failed(no start handshake within 15.0s)``); or, in a stop, for
the child to exit, up to 5 s, then the child is killed (a child whose ``stop()`` writes more than
the link holds cannot exit while the reader waits, and loses the requests it had not yet
written), and for the writer to end, up to 2 s more (the stop then goes on). Every request of the
host waits meanwhile; a host that wants neither hands such a call to a thread of its own. Nor does the dispatch thread wait for
itself: a wait made ON it for an outcome only it can give (``result()`` or ``exception()`` of a
request's future not yet done, an ``Asker.ask`` through a link of this host, also inside a
plug-in's ``stop()`` that a hook's ``disable`` runs) is refused at once
(``DispatchThreadWaitRefused``), and an ask refused so sends nothing. Outside this rule: code of a
host or a plug-in that the dispatch thread runs (a hook, a done-callback, a subscriber, a plug-in's
``start`` or ``stop`` inside a lifecycle call made there) and that waits for its own locks or
events, joins a thread of its own that waits for the dispatch thread (a ``stop()`` that joins a
worker waiting on a request's ``result()``, or, in a ``disable`` on the dispatch thread, a thread
that waits for room in the full hand-off queue, so that ``disable`` does not return), or waits for
an outcome some other way (``concurrent.futures.wait``): the dispatch thread waits as long as that
code does, without end for a ``join()`` with no timeout.

THE LIMIT OF TWO HOSTS IN ONE PROCESS. The rule holds for one host and its own dispatch thread. A
host that runs two (two ``PluginManager`` or ``RequestHost`` objects in one process) and calls
from one into the other can hang, and the library does not see it: a hook on A's dispatch thread
that calls ``B.enable`` waits for B's plug-in lock (B refuses only B's own dispatch thread), while
B's ``disable``, holding that lock, waits in its plug-in's ``stop()`` for a request of A; or each
dispatch thread runs a lifecycle call or a wait of the other host, and each waits for the other. A
host must not make a lifecycle call, or wait for a request's outcome, of one host on the dispatch
thread of another; hand it to a thread of its own.

The checks of a request, in order (REQ-REQREP-ENDINGS): step 0, the message and ``request_id``
(counted, nothing sent); step 1, the stamp (``unstamped``); step 2, the other fields
(``bad-request``); the grant (``not-allowed``; the publish-path guard, which so never runs before
steps 0 to 2); an owner (``unknown-verb``); the owner running (``down``); its pending count and
weight (``busy``); then the request is queued, put on the bus and written to its owner. Every
counter is the host's.

THE SEAM LEFT FOR THE CROSS-PROCESS PART (REQ-REQREP-CROSS-PROCESS-ON-ONE-BUS, not built here):
``SCOPE`` keeps ``verbs/`` and ``replies/`` on this process's bus; no arrival is read from the
bus transport, no owner is announced on ``verbs/<verb>/owner`` and none is looked up there, and
``claimed-requests`` stays 0. :meth:`_owner_of` is where an announced owner would be found, and
:meth:`_decide` where an arrival would enter.

WHEN A DEADLINE FALLS. Each hand-off is stamped with the wall-clock time at which it arrived (a
child's line: when its reader read it), before it waits for room or a lock. A request and an
answer are judged by that time, however late the thread decides them: an answer that arrived
after the deadline is unmatched, and its request ends ``timeout(taken)``. The sweep ends a
request only when no hand-off that arrived at or before its deadline is still waiting.

WHEN A STOPPED RUN ASKS NO MORE. Once a plug-in's run has stopped, its peer may ask no verb. What
the run's last requests get is stated here for the cases its tests run, with the exceptions that
are known; other cases are not specified.
A plug-in in this process: each hand-off is also numbered as it arrives, and the right to ask ends
at a mark in this order taken when the run's ``stop()`` returned (nothing is handed off or waited
for to take it). A request the run's ``stop()`` sends, on the thread that runs it or, with the
hand-off queue not full, from a thread of its own that it joins, is decided under the grant it was
sent with, with the stop on the dispatch thread or on another
(tests/test_reqrep_lifecycle_from_the_dispatch_thread.py,
``test_the_requests_a_run_sends_from_its_stop_are_delivered_wherever_the_disable_runs``); so is
one queued before a stop on the dispatch thread with the hand-off queue full, or sent from the
stop by a thread of its own that still waits for room in it
(``test_the_last_requests_of_a_run_stopped_on_the_dispatch_thread_with_the_hand_off_queue_full``).
A request handed off after the mark, through a ``request_link`` the plug-in kept, is
``not-allowed`` (``test_a_kept_link_used_on_the_dispatch_thread_after_a_disable_there_is_refused``).
A plug-in in its own process takes no mark once its run's ``stop()`` has returned: its right to
ask ends when the host closes its link, which that stop does once it has reaped the child's
process (THE END OF A LINK in ``runner``). The requests the child sends from its ``stop()``, which
reach the host before that close, are decided under the grant they were sent with: one, two or
three of them (the three more than the host reads at once) with the stop on the dispatch thread
and the hand-off queue full; one or two with it idle; two with the stop on another thread, the
queue idle or full (tests/test_reqrep_child_stop_and_its_link.py,
``test_every_request_a_child_sends_from_its_stop_is_delivered``). A line written on the link after
the close, by a process the child left behind that still holds it, is never read
(``test_a_process_the_child_left_behind_sends_after_the_close_to_no_one``,
``test_a_line_a_leftover_writes_after_the_reap_is_not_read_while_the_reader_waits``). A child
whose run's ``stop()`` raised before the close takes the mark
(``test_a_child_whose_stop_raised_before_the_close_asks_no_more``). Known exceptions, measured and
not tested: what such a leftover process wrote BEFORE the close is read as the child's own lines
are, and its requests are decided under the child's grant; the reader of a run that has already
failed (its link broken) stops after the line it is handling, so the lines the link still held
are dropped; and a ``close()`` of the host right after a stop on the dispatch thread with the
queue full can drop lines that had reached the host before the link's close (they are not
decided). A child that the stop had to kill loses the requests it had not yet written (LOCK
ORDER).

RISK (RISK-REQREP-ACCEPTED-LIMITS ``limit-identity``): no stamp holds against code in this
process. An in-process plug-in shares the host's objects. It can publish straight on the bus,
around the guard (subscribers see a forged request; an owner does not, as this core reads no
request off the bus), and through the ``HostLink`` it is given it can reach this host and hand a
publish to ``_publish_from`` as any ``Peer`` it builds, so an owner reads whatever ``stamped_by``
it chose. Only a plug-in in its own process is held to its stamp; run one you do not trust there.
"""
from __future__ import annotations

import heapq
import itertools
import json
import logging
import queue
import threading
import weakref
from concurrent.futures import Future
from datetime import datetime
from typing import Any, Callable, Collection

from composebus.namespace import Scope

from .errors import DispatchThreadWaitRefused
from .requests import (
    HOST_FIELDS, MESSAGE_MAX, PAYLOAD_MAX, REQUEST_QUEUE_BYTES, REQUEST_QUEUE_LIMIT, STAMP_ID_RE,
    V, VERB_RE, Outcome, asked_message, field_problem, is_newer_version, json_size, parse_utc,
    reply_namespace, request_id_ok, request_namespace, stamp_problem, to_ms, utc_now, utc_text,
    verb_of,
)

logger = logging.getLogger(__name__)

#: REQ-REQREP-ENDINGS ``counts``: the host's counters, each the host's own
HOST_COUNTERS = ("answered", "not-delivered", "busy", "down", "timeout-taken", "failed-taken",
                 "unknown-verb", "not-allowed", "unstamped", "bad-request", "no-reply",
                 "newer-version", "unmatched-answers", "answers-refused",
                 "verbs-publishes-refused", "claimed-requests")
_STOP = object()


def _counter_of(outcome: Outcome) -> str:
    if outcome.outcome == "answer":
        return "answered"
    if outcome.outcome == "refusal":
        return outcome.reason or ""
    return "timeout-taken" if outcome.outcome == "timeout" else "failed-taken"


def request_line(namespace: str, body: dict, source: str) -> bytes:
    """The line the host writes to a child for ``body`` on ``namespace``: one bus frame, the same
    bytes every time (the weight of a request is its length, its newline included)."""
    frame = {"ns": namespace, "type": "state", "src": source, "ts": 0, "scope": "local",
             "seq": 0, "val": body}
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


def checked_verbs(verbs: Any, what: str) -> "tuple[str, ...]":
    """``verbs`` as a tuple of verb names; a ValueError names the first that is not one."""
    if isinstance(verbs, str):
        raise ValueError(f'{what} must be a list of verbs, for example ["decision_file"]')
    out = tuple(verbs)
    for verb in out:
        if not (isinstance(verb, str) and VERB_RE.fullmatch(verb)):
            raise ValueError(f'{what}: {verb!r} is not a verb; write for example "decision_file"')
    return out


def _queue_limits(limit: Any, more: "dict[str, Any]") -> "tuple[int, int]":
    unknown = sorted(set(more) - {"request_queue_bytes"})
    if unknown:
        raise TypeError(f"RequestHost() got an unexpected keyword argument {unknown[0]!r}")
    weight = more.get("request_queue_bytes", REQUEST_QUEUE_BYTES)
    for name, value, example in (("request_queue_limit", limit, REQUEST_QUEUE_LIMIT),
                                 ("request_queue_bytes", weight, REQUEST_QUEUE_BYTES)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} {value!r} must be a whole number of 1 or more, "
                             f"for example {example}")
    return limit, weight


class Ticket:
    """The state of one request line given to an owner: ``queued``, ``writing``, ``written``,
    or ``unwritten`` (dropped before its first byte, and never written later). Taken
    (REQ-REQREP-TAKEN) is ``written``; ``writing`` is in doubt."""

    __slots__ = ("state", "_cancel")

    def __init__(self, state: str = "queued", cancel: "Callable[[Ticket], bool] | None" = None):
        self.state, self._cancel = state, cancel

    def cancel(self) -> bool:
        """True when no byte was written and none will be: the request never reached its owner."""
        if self._cancel is not None:
            return self._cancel(self)
        return self.state in ("queued", "unwritten")


class Peer:
    """A peer the host carries, as the host knows it. ``stamp`` None: it cannot be stamped (an
    id that does not fit D-23, or no registered id). ``asks`` None: ``may_ask`` decides (a harness,
    host code); a set: the verbs its consent lets it ask. ``asks_until``: once its run is stopped,
    the number of the last hand-off that grant decides; a request handed off later is
    ``not-allowed``. A child's peer gets none once its run's ``stop()`` has returned: the close of
    its link ends its asks (WHEN A STOPPED RUN ASKS NO MORE). A child peer has ``child``, the
    runner of its process; an in-process peer hears through ``listeners``."""

    def __init__(self, stamp: "str | None", *, asks: "Collection[str] | None" = None,
                 answers: Collection[str] = (), watches: Collection[str] = (), child: Any = None):
        self.stamp = stamp if stamp is not None and stamp_problem(stamp) is None else None
        self.reply_to = reply_namespace(self.stamp) if self.stamp else None
        self.asks = None if asks is None else frozenset(asks)
        self.asks_until: "int | None" = None
        self.answers, self.watches = frozenset(answers), frozenset(watches)
        self.child = child
        self.listeners: "dict[str, Callable[[Any], None]]" = {}

    def tell(self, namespace: str, body: dict, line: bytes) -> None:
        """An ending for this asker: never dropped; for a child, counted in its link's limits."""
        if self.child is not None:
            self.child.deliver_command(line, owed=True)
        elif namespace in self.listeners:
            self.listeners[namespace](body)

    def give(self, namespace: str, body: dict, line: bytes) -> Ticket:
        """A request for this owner, as a COMMAND; taken when the line is written whole, or at
        once for an in-process owner (its handler queue)."""
        if self.child is not None:
            return self.child.deliver_command(line, Ticket())
        listener = self.listeners.get(namespace)
        if listener is not None:
            listener(body)
        return Ticket("written")

    def show(self, line: bytes) -> None:
        """A request for this watcher, as an EVENT: dropped and counted when its queue is full."""
        if self.child is not None:
            self.child.deliver_event(line)


class HostLink:
    """The publish handle of a peer the host carries in its own process (an in-process plug-in, an
    agent's door, a collector): ``publish`` goes through the host's guard and stamp; ``listen``
    hears what the host writes to the peer, directly and never through the bus."""

    def __init__(self, host: "RequestHost", peer: Peer):
        self._host, self._peer, self.reply_to = host, peer, peer.reply_to

    def publish(self, namespace: str, body: Any) -> None:
        self._host._publish_from(self._peer, namespace, body)

    def wall(self) -> datetime:
        """The host's wall clock, against which an owner on this link reads a deadline."""
        return self._host.wall()

    def listen(self, namespace: str, callback: "Callable[[Any], None]") -> None:
        self._peer.listeners[namespace] = callback

    def refuse_wait(self, what: str) -> None:
        """Raise ``DispatchThreadWaitRefused`` when called on this host's dispatch thread, which
        is the one thread that can end what ``what`` would wait for (an ``Asker`` calls it before
        it sends)."""
        self._host._refuse_self_wait(what)


class _HostFuture(Future):
    """The future of a request of a host. ``result()`` and ``exception()`` on that host's own
    dispatch thread, while the future is not done, would wait for the one thread that resolves
    it: they are refused at once (``DispatchThreadWaitRefused``). Done, they answer as ever, and
    on any other thread they wait as ever."""

    def __init__(self, host: "RequestHost"):
        super().__init__()
        self._host = weakref.ref(host)         # a kept future does not keep a closed host

    def _refuse_self_wait(self, what: str) -> None:
        host = self._host()
        if host is not None and not self.done():
            host._refuse_self_wait(what)

    def result(self, timeout: "float | None" = None) -> Any:
        self._refuse_self_wait("result() of a request's future")
        return super().result(timeout)

    def exception(self, timeout: "float | None" = None) -> "BaseException | None":
        self._refuse_self_wait("exception() of a request's future")
        return super().exception(timeout)


class _Ask:
    """One request while the dispatch thread decides it."""

    __slots__ = ("peer", "verb", "body", "size", "future", "rid", "owner", "line", "msg")

    def __init__(self, peer: Peer, verb: str, body: Any, size: int, future: "Future | None"):
        self.peer, self.verb, self.body, self.size, self.future = peer, verb, body, size, future
        self.rid = self.owner = self.line = self.msg = None


class _Pending:
    __slots__ = ("key", "asker", "future", "verb", "owner", "reply_to", "weight", "ticket", "seq",
                 "deadline")


class RequestHost:
    """The host role without child plug-ins (see the module text)."""

    #: where ``verbs/`` and ``replies/`` travel: this process's bus only in the in-host core
    SCOPE = Scope.LOCAL
    #: the wall clock that ``deadline`` is checked against (a test seam)
    wall: "Callable[[], datetime]" = staticmethod(utc_now)
    #: the hand-offs that may wait for the dispatch thread; a receiver waits beyond that
    JOBS_MAX = 4096
    #: how long the dispatch thread sleeps at most while a deadline is pending, in seconds
    LOOK_S = 0.05

    def __init__(self, bus, *, name: str, host_verbs: Collection[str] = (),
                 request_queue_limit: int = REQUEST_QUEUE_LIMIT, **more_limits: int):
        if not (isinstance(name, str) and STAMP_ID_RE.fullmatch(name)):
            raise ValueError(f"name {name!r} must be 1 to 64 characters of [A-Za-z0-9_.-], a "
                             'letter or digit first, for example "main"')
        self.name, self._bus_obj = name, bus
        self._limit, self._weight = _queue_limits(request_queue_limit, more_limits)
        self._host_verbs = set(checked_verbs(host_verbs, "host_verbs"))
        self._host_peer = Peer(f"host:{name}")
        self._owners: "dict[str, Peer]" = {}
        self._bound: "list[Any]" = []          # the Owner objects given to register_owner
        self._hooks: "dict[int, Callable[[str, str, bool], bool] | None]" = {2: None, 3: None}
        self._counts = dict.fromkeys(HOST_COUNTERS, 0)
        self._counts_lock = threading.Lock()
        self._pending: "dict[tuple[str, str], _Pending]" = {}
        self._deadlines: "list[tuple[datetime, int, tuple[str, str]]]" = []
        self._seq = itertools.count(1)
        self._load: "dict[int, list[int]]" = {}
        self._declared: "set[str]" = set()
        self._jobs: "queue.Queue[Any]" = queue.Queue(self.JOBS_MAX)
        self._thread: "threading.Thread | None" = None
        self._thread_lock = threading.Lock()
        #: held for no wait: the closed check, the put that finds room, and the count of puts
        #: that wait for room, which ``close`` and ``_drained`` wait out on ``_puts_done``
        self._submit_lock = threading.Lock()
        self._puts_done = threading.Condition(self._submit_lock)
        self._putting = 0
        self._arrivals: "dict[Any, datetime]" = {}   # hand-offs not yet run, oldest first
        self._arrivals_lock = threading.Lock()
        #: every hand-off is numbered as it arrives, under the arrivals lock, in the order of
        #: arrival; ``_handoff`` is the number of the one being decided (an asker's grant reads it)
        self._handoffs = itertools.count(1)
        self._handoff = 0
        self._pending_lock = threading.Lock()  # every resolver takes it; close() swaps under it
        self._now = utc_now()                  # the arrival of the hand-off being decided
        self._closed = False

    # ---- the public face (API-REQREP-LIBRARY) ----------------------------------- #
    @property
    def dispatch_thread(self) -> threading.Thread:
        """The ONE thread on which this host decides and ends every request (on a closed host
        that never started it, a thread that is never started). It is started on first use and
        holds this host until :meth:`close` stops it."""
        with self._thread_lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True,
                                                name=f"request-dispatch-{self.name}")
                if not self._closed:
                    self._thread.start()
            return self._thread

    def set_may_ask(self, layer: int, hook: "Callable[[str, str, bool], bool] | None") -> None:
        """Set (or, with None, unset) the ``may_ask`` hook of layer 2 or 3. The host calls it as
        ``hook(stamped_by, verb, verified)``; a hook that takes other arguments raises when it is
        called, and so refuses (``not-allowed``), as any hook that raises does."""
        if layer not in (2, 3) or isinstance(layer, bool):
            raise ValueError(f"layer {layer!r} must be 2 or 3")
        if hook is not None and not callable(hook):
            raise ValueError(f"hook {hook!r} must be callable(stamped_by, verb, verified) -> "
                             "bool, or None")
        self._hooks[layer] = hook

    def may_ask(self, stamped_by: str, verb: str, verified: bool) -> bool:
        """Layer 2's hook, then layer 3's, each called as ``hook(stamped_by, verb, verified)``:
        True only when at least one is set and every one that is set returns True; an unset layer
        is skipped; the first False ends the check; a hook that raises counts as False; none set
        is False. ``verified`` is True for a stamp this host wrote itself, a peer it carries; in
        this core every asker that reaches the hook is one."""
        hooks = [hook for hook in (self._hooks[2], self._hooks[3]) if hook is not None]
        for hook in hooks:
            try:
                allowed = hook(stamped_by, verb, verified) is True
            except Exception:                 # noqa: BLE001 - a hook that raises refuses
                logger.warning("may_ask hook raised for %s and %r; refused", stamped_by, verb,
                               exc_info=True)
                allowed = False
            if not allowed:
                return False
        return bool(hooks)

    def carry(self, stamp: str) -> HostLink:
        """Carry a peer in this process: a harness whose id this host registered (an agent's door,
        ``harness:agent-<id>``), or code of this host (``host:<name>``). The link publishes
        through the guard; a stamp that is not of these, or whose id does not fit D-23, gives a
        peer that cannot be stamped, so each of its requests is ``unstamped``."""
        return HostLink(self, self._carrier(stamp))

    def register_owner(self, owner: Any) -> None:
        """An in-process ``Owner`` of one verb, which this host then owns. ValueError when the
        verb has another owner, naming it."""
        verb = owner.verb

        def bind() -> None:
            other = self._other_owner(verb)
            if other is not None:
                raise ValueError(f'"{verb}" belongs to {other}')
            owner.bind(HostLink(self, self._host_peer))
            self._bound.append(owner)
            self._host_peer.answers = self._host_peer.answers | {verb}
            self._host_verbs.add(verb)
            self._owners[verb] = self._host_peer
            self._declare(request_namespace(verb))
        self._call(bind)

    def request(self, carrier: str, verb: str, payload: Any, *, request_id: str,
                deadline: datetime, **idem: Any) -> "Future[Outcome]":
        """A request of an asker inside this host (``harness:<id>`` or ``host:<name>``), with
        ``idem_key`` as a keyword. It never raises for a field: every outcome, ``bad-request`` and
        the outcomes at once included, resolves the future once, on the dispatch thread."""
        unknown = sorted(set(idem) - {"idem_key"})
        if unknown:
            raise TypeError(f"request() got an unexpected keyword argument {unknown[0]!r}")
        future: "Future[Outcome]" = _HostFuture(self)
        body = _asked_body(verb, payload, request_id, deadline, idem.get("idem_key"))
        peer = self._carrier(carrier)
        if not self._submit(lambda: self._decide_request(
                _Ask(peer, verb, body, json_size(body), future))):
            self._count("not-delivered")      # the host is closed: it reached no owner
            future.set_result(Outcome.of(request_id if isinstance(request_id, str) else "",
                                         "refusal", "not-delivered"))
        return future

    def _publish_from(self, peer: Peer, namespace: str, body: Any) -> None:
        """A publish of a peer this host carries in its own process (``HostLink.publish``)."""
        self._submit(lambda: self._decide(peer, namespace, body, json_size(body)))

    def counts(self) -> "dict[str, int]":
        """The host's counts (REQ-REQREP-ENDINGS); any thread may call it."""
        with self._counts_lock:
            return dict(self._counts)

    def owner_load(self, verb: str) -> "tuple[int, int]":
        """(pending requests, their weight in bytes) of ``verb``'s owner now."""
        owner, _ = self._owner_of(verb)
        load = self._load.get(id(owner), [0, 0]) if owner is not None else [0, 0]
        return load[0], load[1]

    def close(self) -> None:
        """Stop the dispatch thread and the workers of the owners given to ``register_owner``. A
        request still pending is forgotten, as at a restart; an in-process future of one resolves
        as ``timeout(taken)`` (the host cannot tell). A request after it is ``not-delivered``, and
        so is every request the dispatch thread decides after it, also one it still decides when
        this gives up waiting for it: none becomes pending. On the dispatch thread itself it never
        waits: that thread ends what is queued as not-delivered after the job it runs, and stops."""
        on_dispatch = threading.current_thread() is self._thread
        if on_dispatch:
            self._closed = True                # no wait for the submit lock, room or itself
        else:
            with self._submit_lock:
                first, self._closed = not self._closed, True
                # the puts that already wait for room go first; the lock is let go meanwhile
                self._puts_done.wait_for(lambda: self._putting == 0)
            if first and self._thread is not None:   # one stop marker: a later call puts none
                self._jobs.put((None, _STOP))  # room is the dispatch thread's: no lock is held
        for owner in self._bound:
            owner.close()
        if not on_dispatch and self._thread is not None and self._thread.is_alive():
            self._thread.join(5)
        with self._pending_lock:
            pending, self._pending = self._pending, {}
        for pend in pending.values():
            if pend.future is not None and not pend.future.done():
                pend.future.set_result(Outcome.of(pend.key[1], "timeout", "taken"))

    def _refuse_self_wait(self, what: str) -> None:
        """A wait for an outcome only the dispatch thread can give, made on that thread, is
        refused at once (LOCK ORDER in the module text)."""
        if threading.current_thread() is self._thread:
            raise DispatchThreadWaitRefused(self.name, what)

    # ---- what a subclass decides (PluginManager) -------------------------------- #
    def _the_bus(self):
        return self._bus_obj

    def _owner_of(self, verb: str) -> "tuple[Peer | None, bool]":
        """(the owner's peer, whether it is running). ``(None, False)``: no owner, the
        ``unknown-verb`` step; ``(None, True)`` never. The cross-process part would look at an
        owner announced on the bus here."""
        peer = self._owners.get(verb)
        if peer is not None:
            return peer, True
        return (self._host_peer, False) if verb in self._host_verbs else (None, False)

    def _other_owner(self, verb: str) -> "str | None":
        """Who else owns ``verb``, in words; None when it is free for this host's own code."""
        return "the host" if verb in self._owners else None

    def _watchers(self, verb: str) -> "list[Peer]":
        """The child peers whose consent lets them watch ``verb``; none without children."""
        return []

    def _refused_publish(self, peer: Peer, namespace: str, why: str) -> None:
        """A child's own count and log of a refused publish (PluginManager)."""

    # ---- the dispatch thread ------------------------------------------------------ #
    def _submit(self, job: "Callable[[], None]") -> bool:
        """Hand ``job`` to the dispatch thread (run it now when called on it); False when the host
        is closed and the job is dropped. A caller that finds the queue full waits for room with
        no lock of this host held: it is counted in ``_putting`` under the submit lock, which it
        lets go first, so a thread that waits for that lock never waits for the dispatch thread.
        Each hand-off is stamped and numbered as it arrives, before any wait for room."""
        if threading.current_thread() is self._thread:
            outer = self._now, self._handoff   # its own arrival, not the running job's
            with self._arrivals_lock:
                self._now, self._handoff = self.wall(), next(self._handoffs)
            try:
                job()
            finally:
                self._now, self._handoff = outer
            return True
        with self._arrivals_lock:              # stamped as it arrives, before any wait for room
            job = self._numbered(job, next(self._handoffs))
            at = self._arrivals[job] = self.wall()
        with self._submit_lock:
            dropped = self._closed or not self.dispatch_thread.is_alive()
            if not dropped:
                try:
                    self._jobs.put_nowait((at, job))
                    return True
                except queue.Full:
                    self._putting += 1         # close() and _drained() wait for it
        if dropped:                            # logged with no lock held: a handler may submit
            logger.warning("request host %s is closed: a hand-off is dropped", self.name)
            with self._arrivals_lock:
                del self._arrivals[job]
            return False
        try:
            self._jobs.put((at, job))          # room is made by the dispatch thread
        finally:
            with self._submit_lock:
                self._putting -= 1
                self._puts_done.notify_all()
        return True

    def _numbered(self, job: "Callable[[], None]", number: int) -> "Callable[[], None]":
        """``job`` as the dispatch thread runs it: as the hand-off of ``number``."""
        def run() -> None:
            self._handoff = number
            job()
        return run

    def _end_asks(self, peer: Peer) -> None:
        """Take ``peer``'s right to ask away behind the hand-offs made before this call: it marks
        their order (``asks_until``), and a request of the peer handed off later is
        ``not-allowed``. Nothing is handed off or waited for to take the mark, on the dispatch
        thread as on any other. What the requests handed off before it get, in the cases the
        tests run: WHEN A STOPPED RUN ASKS NO MORE. The stop of a plug-in in its own process does
        not call it once its run's stop has returned: the close of the child's link ends that
        right there."""
        with self._arrivals_lock:
            peer.asks_until = next(self._handoffs)

    def _call(self, job: "Callable[[], Any]") -> Any:
        """Run ``job`` on the dispatch thread and wait for it; its exception is raised here. On a
        closed host there is no such thread and nothing to race with: it runs here."""
        done, box = threading.Event(), {}

        def run() -> None:
            try:
                box["value"] = job()
            except BaseException as exc:      # noqa: BLE001 - handed back to the caller
                box["error"] = exc
            finally:
                done.set()
        if threading.current_thread() is self._thread:
            self._submit(run)                  # run here and now: no wait
        elif not self._submit(run):
            return job()
        else:
            done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _run(self) -> None:
        while True:
            try:
                at, job = self._jobs.get(timeout=self._idle_s())
            except queue.Empty:
                if self._closed and self._drained():
                    return
                at, job = self.wall(), None
            if job is _STOP:
                return
            self._now = at
            for one in (self._expire_due, job):
                if one is not None:
                    try:
                        one()
                    except Exception:         # noqa: BLE001 - the one thread never dies
                        logger.exception("request host %s: a hand-off failed", self.name)
            with self._arrivals_lock:
                self._arrivals.pop(job, None)

    def _drained(self) -> bool:
        """Closed on the dispatch thread, no stop marker comes: the loop stops once no hand-off is
        queued or half made (a submitter that passed the closed check and waits for room is
        counted in ``_putting``). The lock is held for no wait here, nor by anyone else."""
        with self._submit_lock:
            return self._putting == 0 and self._jobs.empty()

    def _idle_s(self) -> float:
        return 0.0 if self._closed else self.LOOK_S if self._deadlines else 0.5

    # ---- deciding --------------------------------------------------------------------- #
    def _decide(self, peer: Peer, namespace: Any, body: Any, size: int) -> None:
        """A publish of a carried peer under ``verbs/`` or ``replies/``."""
        verb = verb_of(namespace)
        if verb is not None:
            self._decide_request(_Ask(peer, verb, body, size, None))
        elif isinstance(namespace, str) and namespace.startswith("replies/") \
                and self._may_answer(peer):
            self._decide_owner_message(peer, namespace, body, size)
        else:
            self._refuse_publish(peer, namespace, "only the host publishes there")

    def _decide_request(self, ask: _Ask) -> None:
        body = ask.body
        rid = body.get("request_id") if isinstance(body, dict) else None
        if ask.size > MESSAGE_MAX or not isinstance(body, dict) or not request_id_ok(rid):
            self._step_0_failed(ask, rid)
            return
        ask.rid = rid
        reason = (self._closed_reason() or self._stamp_reason(ask) or self._field_reason(ask)
                  or self._grant_reason(ask) or self._duplicate_reason(ask)
                  or self._owner_reason(ask) or self._load_reason(ask)
                  or self._closed_reason())   # again: close() may come during a slow may_ask
        if reason is not None:
            self._refuse(ask, reason)
        else:
            self._queue(ask)

    def _step_0_failed(self, ask: _Ask, rid: Any) -> None:
        """Counted, and nothing sent: there is no request_id to trust. An in-process future is
        resolved all the same (it needs no message)."""
        self._count("bad-request")
        if ask.future is not None:
            ask.future.set_result(Outcome.of(rid if isinstance(rid, str) else "", "refusal",
                                             "bad-request"))
        else:
            self._count("no-reply")

    def _closed_reason(self) -> "str | None":
        return "not-delivered" if self._closed else None

    def _stamp_reason(self, ask: _Ask) -> "str | None":
        stamped = ask.peer.stamp is not None and STAMP_ID_RE.fullmatch(self._bus_id()) is not None
        return None if stamped and not any(k in ask.body for k in HOST_FIELDS) else "unstamped"

    def _field_reason(self, ask: _Ask) -> "str | None":
        if field_problem(ask.body, ask.verb, self._now) is None \
                and self._duplicate_reason(ask) is None:
            return None
        if is_newer_version(ask.body):
            self._count("newer-version")
        return "bad-request"

    def _duplicate_reason(self, ask: _Ask) -> "str | None":
        """The asker's request_id is pending already; asked again after may_ask, since the hook
        may have asked with it meanwhile."""
        return "bad-request" if (ask.peer.stamp, ask.rid) in self._pending else None

    def _grant_reason(self, ask: _Ask) -> "str | None":
        peer = ask.peer
        if peer.asks_until is not None and self._handoff > peer.asks_until:
            allowed = False                    # handed off after its run was stopped
        else:
            allowed = ask.verb in peer.asks if peer.asks is not None \
                else self.may_ask(peer.stamp, ask.verb, True)   # a peer this host carries
        if allowed:
            return None
        self._refuse_publish(peer, request_namespace(ask.verb), "not allowed by consent")
        return "not-allowed"

    def _owner_reason(self, ask: _Ask) -> "str | None":
        owner, running = self._owner_of(ask.verb)
        if owner is None:
            return "unknown-verb"
        ask.owner = owner
        return None if running else "down"

    def _load_reason(self, ask: _Ask) -> "str | None":
        ask.msg = self._request_message(ask)
        ask.line = request_line(request_namespace(ask.verb), ask.msg, ask.peer.stamp)
        count, held = self._load.get(id(ask.owner), (0, 0))
        if count >= self._limit or held + len(ask.line) > self._weight:
            return "busy"
        return None

    def _request_message(self, ask: _Ask) -> dict:
        """What the host puts on the bus and writes to the owner: the asker's fields it reads, in
        a fixed order, and its own three. An unknown field, ``origin_stamp`` and ``far_outcome``
        among them, is not carried."""
        body = ask.body
        msg = asked_message(ask.rid, _deadline_of(body), ask.verb, body["payload"],
                            body.get("idem_key"))
        msg["deadline"] = body["deadline"]           # unchanged, to the millisecond
        msg.update(stamped_by=ask.peer.stamp, bus_id=self._bus_id(), reply_to=ask.peer.reply_to)
        return msg

    def _queue(self, ask: _Ask) -> None:
        pend = _Pending()
        pend.key, pend.asker, pend.future = (ask.peer.stamp, ask.rid), ask.peer, ask.future
        pend.verb, pend.owner, pend.reply_to = ask.verb, ask.owner, ask.peer.reply_to
        pend.weight, pend.seq, pend.ticket = len(ask.line), next(self._seq), Ticket("unwritten")
        pend.deadline = _deadline_of(ask.body)
        self._pending[pend.key] = pend
        heapq.heappush(self._deadlines, (pend.deadline, pend.seq, pend.key))
        load = self._load.setdefault(id(ask.owner), [0, 0])
        load[0] += 1
        load[1] += pend.weight
        namespace = request_namespace(ask.verb)
        self._publish(namespace, ask.msg, ask.peer.stamp)
        pend.ticket = ask.owner.give(namespace, ask.msg, ask.line)
        for watcher in self._watchers(ask.verb):
            if watcher is not ask.owner:
                watcher.show(ask.line)

    def _refuse(self, ask: _Ask, reason: str) -> None:
        self._count(reason)
        outcome = Outcome.of(ask.rid, "refusal", reason)
        peer = ask.peer
        msg = self._ending(outcome, peer.stamp, peer.reply_to, ask.verb, self._host_peer.stamp)
        self._tell(peer, ask.future, msg, outcome)

    def _refuse_publish(self, peer: Peer, namespace: Any, why: str) -> None:
        """A publish under ``verbs/`` or ``replies/`` that the guard refuses: counted, logged by
        the child's limited log, and never on the bus."""
        self._count("verbs-publishes-refused")
        self._refused_publish(peer, namespace, why)

    # ---- an owner's message ------------------------------------------------------------- #
    def _decide_owner_message(self, peer: Peer, namespace: str, body: Any, size: int) -> None:
        pend = self._match(namespace, body, size)
        if pend is None or self._now > pend.deadline:   # arrived after d: the sweep ends it
            self._count("unmatched-answers")
            return
        if not self._is_owner(pend, peer):
            self._refuse_publish(peer, namespace, "not the owner of the verb")
            return
        kind, payload = body.get("outcome"), body.get("payload")
        if kind == "answer" and isinstance(payload, dict) and json_size(payload) <= PAYLOAD_MAX:
            self._end(pend, Outcome.of(pend.key[1], "answer", payload=payload), peer.stamp)
            return
        if not (kind == "error" and "payload" not in body):
            self._count("answers-refused")     # O2: relay, any other outcome, a bad answer
        self._end(pend, Outcome.of(pend.key[1], "failed", "owner-error"))

    @staticmethod
    def _may_answer(peer: Peer) -> bool:
        """The guard on a reply namespace: only a peer that owns a verb may publish there."""
        return bool(peer.answers)

    @staticmethod
    def _is_owner(pend: _Pending, peer: Peer) -> bool:
        """O1, the publisher: the owner of the PENDING ENTRY's verb (the message's own ``verb`` is
        not read)."""
        return pend.owner is peer

    def _match(self, namespace: str, body: Any, size: int) -> "_Pending | None":
        """O0 and O1: the pending request that ``to`` and ``request_id`` name, published on its
        ``reply_to`` and no other name; None when nothing matches."""
        if size > MESSAGE_MAX or not isinstance(body, dict):
            return None
        to, rid = body.get("to"), body.get("request_id")
        if not (isinstance(to, str) and isinstance(rid, str)):
            return None
        pend = self._pending.get((to, rid))
        return pend if pend is not None and pend.reply_to == namespace else None

    # ---- endings -------------------------------------------------------------------------- #
    def _end(self, pend: _Pending, outcome: Outcome, stamp: "str | None" = None) -> None:
        """The one ending of a pending request; the host keeps no mark of it."""
        with self._pending_lock:               # close() swaps the table out under it
            if self._pending.get(pend.key) is not pend:
                return
            del self._pending[pend.key]
        load = self._load.get(id(pend.owner))
        if load is not None:
            load[0] -= 1
            load[1] -= pend.weight
        self._count(_counter_of(outcome))
        msg = self._ending(outcome, pend.key[0], pend.reply_to, pend.verb,
                           stamp or self._host_peer.stamp)
        self._tell(pend.asker, pend.future, msg, outcome)

    def _ending(self, outcome: Outcome, to: "str | None", reply_to: "str | None", verb: str,
                stamp: str) -> dict:
        msg = {"v": V, "request_id": outcome.request_id, "to": to, "reply_to": reply_to,
               "bus_id": self._bus_id(), "stamped_by": stamp, "verb": verb,
               "outcome": outcome.outcome}
        if outcome.outcome == "answer":
            msg["payload"] = outcome.payload
            return msg
        msg.update(reason=outcome.reason, text=outcome.text)
        if outcome.reached:
            msg["reached"] = True
        return msg

    def _tell(self, peer: Peer, future: "Future | None", msg: dict, outcome: Outcome) -> None:
        """An ending to its asker: an in-process future, or the asker's own reply namespace; a
        reply to a peer inside this process is never put on the bus."""
        if future is not None:
            if not future.done():
                future.set_result(outcome)
            return
        if peer.reply_to is None:
            return
        line = request_line(peer.reply_to, msg, msg["stamped_by"])
        if peer.child is not None:
            self._publish(peer.reply_to, msg, msg["stamped_by"])
        peer.tell(peer.reply_to, msg, line)

    def _expire_due(self, now: "datetime | None" = None) -> None:
        """One pass over the deadlines due at ``now`` (the wall clock), and never past the arrival
        of a hand-off not yet run: not taken is ``not-delivered``, taken or in doubt is
        ``timeout(taken)``."""
        now = self.wall() if now is None else now
        with self._arrivals_lock:
            now = min(now, next(iter(self._arrivals.values()), now))
        while self._deadlines and self._deadlines[0][0] <= now:
            _, seq, key = heapq.heappop(self._deadlines)
            pend = self._pending.get(key)
            if pend is None or pend.seq != seq:
                continue
            if pend.ticket.cancel():
                self._end(pend, Outcome.of(key[1], "refusal", "not-delivered"))
            else:
                self._end(pend, Outcome.of(key[1], "timeout", "taken"))

    def _owner_gone(self, owner: Peer) -> None:
        """The owner's process exited, or it stops: at once, every request written to it, or
        written in part, is ``failed(taken)`` (``owner-stopped``); every one not written yet is
        ``not-delivered``, and its line is never written later."""
        for pend in [p for p in self._pending.values() if p.owner is owner]:
            if pend.ticket.cancel():
                self._end(pend, Outcome.of(pend.key[1], "refusal", "not-delivered"))
            else:
                self._end(pend, Outcome.of(pend.key[1], "failed", "owner-stopped"))

    # ---- small things ------------------------------------------------------------------------ #
    def _carrier(self, stamp: Any) -> Peer:
        kind, _, ident = stamp.partition(":") if isinstance(stamp, str) else ("", "", "")
        ok = stamp_problem(stamp) is None and (
            kind == "harness" or (kind == "host" and ident == self.name))
        return self._host_peer if ok and kind == "host" else Peer(stamp if ok else None)

    def _bus_id(self) -> str:
        bus = self._the_bus()
        return str(getattr(bus, "bus_id", None) or self.name) if bus is not None else self.name

    def _declare(self, namespace: str) -> None:
        bus = self._the_bus()
        if bus is not None and namespace not in self._declared:
            bus.declare_command(namespace, scope=self.SCOPE, keeps_value=False)
            self._declared.add(namespace)

    def _publish(self, namespace: str, msg: dict, source: "str | None") -> None:
        bus = self._the_bus()
        if bus is not None:
            self._declare(namespace)
            bus.publish_state(namespace, msg, source=source or "")

    def _count(self, name: str, by: int = 1) -> None:
        with self._counts_lock:
            self._counts[name] += by


def _deadline_of(body: dict) -> datetime:
    return parse_utc(body.get("deadline"))


def _asked_body(verb: Any, payload: Any, request_id: Any, deadline: Any,
                idem_key: Any) -> dict:
    """The message an in-process asker's call stands for. A field that is wrong is kept as it is,
    so that the host's checks refuse it in their order, never this call."""
    aware = isinstance(deadline, datetime) and deadline.tzinfo is not None
    body = {"v": V, "request_id": request_id,
            "deadline": utc_text(to_ms(deadline)) if aware else repr(deadline),
            "verb": verb, "payload": payload}
    if idem_key is not None:
        body["idem_key"] = idem_key
    return body
