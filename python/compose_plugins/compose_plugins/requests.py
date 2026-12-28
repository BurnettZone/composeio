"""Request and reply on the bus, layer 1 of three (contract 0.7; [SPEC:REQREP-REQUEST-REPLY]).

A question that only one owner can answer is a REQUEST: an ordinary bus message on its verb's
own namespace, ``verbs/<verb>/request``. It comes back on the asker's reply namespace,
``replies/<kind>/<id>``, as ONE of ten outcomes: the owner's answer, or a refusal, a timeout or
a failure that the host writes. Both names are commands declared ``keeps_value=False``
(composebus 0.1.8): afterwards each holds no value (``get_state`` reads None) and a subscriber
that comes later is given none of them. The known exception: the bus's ``message_log`` (its last
1,000 messages, a public property) still holds the values published there; on a host, each
request with its payload, ``stamped_by`` and ``reply_to``. The host, not the asker, writes who
sent a request (``stamped_by``), the bus it came by (``bus_id``) and where its outcome goes
(``reply_to``); a request that carries any of the three is refused.

This module is the asker's library (:class:`Asker`), the owner's base class (:class:`Owner`),
what the two read (:class:`Request`, :class:`Outcome`), the fixed texts, and the field rules
that the host and both libraries share. The host role is :class:`RequestHost`, in
``compose_plugins.reqhost`` and imported here; ``PluginManager`` is built on it.

Layer 1 keeps no record by which to know a repeat: a repeat after ``timeout(taken)`` carries a NEW
``request_id`` and the SAME ``idem_key``, and each verb's owner makes it harmless by its own
means. An owner handles one request at a time.

NOT BUILT HERE (the in-host core): a request between two processes on one bus (the owner
announcement, the claimed stamp, ``arrived_via`` written by a receiving host, ``local_only_verbs``)
and everything of a bridge. ``Request.arrived_via`` is always None in this build, so
``stamp_verified`` is always True; the reserved bridge names are ignored as the spec says.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: the one version of every message of this primitive
V = 1
#: a verb name: one word, or two joined by ONE dot (``<category>.<action>``, ``notify.send``). The one
#: definition: the host, both libraries, the manifest and the consent grants all check it from here
VERB = r"[a-z][a-z0-9_-]{0,31}(?:\.[a-z][a-z0-9_-]{0,31})?"
VERB_RE = re.compile(VERB)
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
IDEM_KEY_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
#: D-23: the ``<id>`` of a stamp, of every kind, and a ``bus_id``
STAMP_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
UTC_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
#: the four kinds of a stamp; ``bridge`` is reserved for the bridge spec and refused in 0.7.0
STAMP_KINDS = ("plugin", "harness", "host", "bridge")
STAMP_MAX = 256                       # D-19
MESSAGE_MAX = 256 * 1024              # D-15
PAYLOAD_MAX = 64 * 1024               # D-16
DEADLINE_AHEAD_S = 300.0              # D-16, D-01
WITHIN_S = 30.0                       # D-01
REPLY_GRACE_S = 2.0                   # D-07
REQUEST_QUEUE_LIMIT = 256             # D-02
REQUEST_QUEUE_BYTES = 4 * 1024 * 1024  # D-03
VERBS_MAX = 16                        # D-14
#: the fields only a host writes on a request
HOST_FIELDS = ("stamped_by", "bus_id", "reply_to")
#: what an asker writes; nothing else of its message is read
ASKER_FIELDS = ("v", "request_id", "deadline", "verb", "payload", "idem_key")
#: the names reserved for the bridge spec (REQ-REQREP-BRIDGES): no peer of 0.7.0 uses them,
#: so each is an unknown field (ignored, never put on the bus) or a refused value
RESERVED_BRIDGE_NAMES = ("origin_stamp", "far_outcome", "relay", "bridge", "verb_routes")

FAILED_TEXT = ("The owner took the request and reported a failure. It may have been partly "
               "applied. Do not send it again; read its effect first.")
#: SCHEMA-REQREP-OUTCOMES: the one fixed text of each outcome but ``answer``
TEXTS = {
    ("refusal", "not-delivered"): "The request did not reach its owner. It is safe to send it "
                                  "again.",
    ("refusal", "busy"): "The owner has too many requests waiting. It is safe to send it again "
                         "later.",
    ("refusal", "down"): "The owner is not running. Do not send it again until the owner is up; "
                         "read its state first.",
    ("timeout", "taken"): "The request was sent and no answer came by the deadline. It may have "
                          "been applied. Do not send it again; read its effect first.",
    ("failed", "owner-error"): FAILED_TEXT,
    ("failed", "owner-stopped"): FAILED_TEXT,
    ("refusal", "unknown-verb"): "No plug-in or host answers this verb. Check the verb name; "
                                 "sending it again will not help.",
    ("refusal", "not-allowed"): "Your consent does not cover this verb. Only the operator can "
                                "grant it. Stop and ask the operator.",
    ("refusal", "unstamped"): "The host did not stamp this request, so it is not answered. You "
                              "cannot repair your own identity. Stop and report it to the "
                              "operator.",
    ("refusal", "bad-request"): "The request breaks the rules of its fields. Fix the request "
                                "before sending it again.",
}
#: the two refusals that stop an agent; ``failed(taken)`` is not one
STOP_REASONS = frozenset({"not-allowed", "unstamped"})
OUTCOME_KINDS = ("answer", "refusal", "timeout", "failed")


# --------------------------------------------------------------------------- #
# The shared rules: texts, times, stamps, sizes, fields
# --------------------------------------------------------------------------- #
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_text(when: datetime) -> str:
    """``when`` as this primitive writes UTC: three fraction digits and ``Z`` (cut, not
    rounded, to the millisecond)."""
    when = when.astimezone(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def parse_utc(text: Any) -> "datetime | None":
    """A UTC text of this primitive as an aware datetime; None for anything else."""
    if not isinstance(text, str) or UTC_RE.fullmatch(text) is None:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def to_ms(when: datetime) -> datetime:
    """``when`` cut to the millisecond, as it travels."""
    return when.replace(microsecond=when.microsecond // 1000 * 1000)


def stamp_problem(stamp: Any) -> "str | None":
    """The STRICT check of a ``stamped_by`` in 0.7.0: ``<kind>:<id>`` of the four kinds, ``<id>``
    of D-23, at most 256 characters, and never ``bridge`` (no peer of 0.7.0 is a bridge;
    ``bridge:<id> for <original>`` fails the id alphabet besides). None when it passes."""
    if not isinstance(stamp, str) or len(stamp) > STAMP_MAX:
        return "is not a text of at most 256 characters"
    kind, sep, ident = stamp.partition(":")
    if not sep or kind not in STAMP_KINDS or STAMP_ID_RE.fullmatch(ident) is None:
        return "is not <kind>:<id> with a kind of plugin, harness or host"
    if kind == "bridge":
        return "is a bridge stamp, which no peer of contract 0.7 can have"
    return None


def reply_namespace(stamp: str) -> str:
    """The reply namespace of a stamp: ``plugin:printer`` gives ``replies/plugin/printer``."""
    kind, _, ident = stamp.partition(":")
    return f"replies/{kind}/{ident}"


def request_namespace(verb: str) -> str:
    return f"verbs/{verb}/request"


def verb_of(namespace: Any) -> "str | None":
    """The verb of ``verbs/<verb>/request``; None for any other name."""
    if not isinstance(namespace, str):
        return None
    parts = namespace.split("/")
    if len(parts) == 3 and parts[0] == "verbs" and parts[2] == "request" \
            and VERB_RE.fullmatch(parts[1]):
        return parts[1]
    return None


def is_request_name(namespace: Any) -> bool:
    """A name under ``verbs/`` or ``replies/``: what the host's guard decides."""
    return isinstance(namespace, str) and namespace.startswith(("verbs/", "replies/"))


def json_size(value: Any) -> int:
    """The UTF-8 bytes of ``value``'s compact JSON text: how a payload and a message are
    measured. A value that JSON cannot carry measures as too large."""
    try:
        return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return MESSAGE_MAX + 1


def new_request_id() -> str:
    """D-11: ``r-`` and 16 lower-case hex digits from a secure source."""
    return "r-" + secrets.token_hex(8)


def _v_problem(body: dict, verb: str, now: datetime) -> "str | None":
    v = body.get("v")
    return None if type(v) is int and v == V else f"v {v!r} is not {V}"


def _deadline_problem(body: dict, verb: str, now: datetime) -> "str | None":
    deadline = parse_utc(body.get("deadline"))
    if deadline is None:
        return "deadline is not UTC with three fraction digits and Z"
    if not now <= deadline <= now + timedelta(seconds=DEADLINE_AHEAD_S):
        return "deadline is not between now and now + 300 s"
    return None


def _verb_problem(body: dict, verb: str, now: datetime) -> "str | None":
    named = body.get("verb")
    if not (isinstance(named, str) and VERB_RE.fullmatch(named)):
        return f"verb is not a verb ({VERB})"
    return None if named == verb else "verb is not the verb of the namespace"


def _payload_problem(body: dict, verb: str, now: datetime) -> "str | None":
    payload = body.get("payload")
    if not isinstance(payload, dict):
        return "payload is not a JSON object"
    return None if json_size(payload) <= PAYLOAD_MAX else "payload is over 64 KiB"


def _idem_problem(body: dict, verb: str, now: datetime) -> "str | None":
    if "idem_key" not in body:
        return None
    key = body["idem_key"]
    return None if isinstance(key, str) and IDEM_KEY_RE.fullmatch(key) else \
        "idem_key is not 1 to 128 characters of [A-Za-z0-9_.:-]"


#: step 2 of SCHEMA-REQREP-FIELD-BOUNDS, in its order
STEP_2 = (_v_problem, _deadline_problem, _verb_problem, _payload_problem, _idem_problem)


def field_problem(body: dict, verb: str, now: datetime) -> "str | None":
    """The first field of step 2 that breaks its rule, or None."""
    for check in STEP_2:
        problem = check(body, verb, now)
        if problem is not None:
            return problem
    return None


def is_newer_version(body: dict) -> bool:
    v = body.get("v")
    return type(v) is int and v > V


def request_id_ok(value: Any) -> bool:
    return isinstance(value, str) and REQUEST_ID_RE.fullmatch(value) is not None


# --------------------------------------------------------------------------- #
# What an asker and an owner read
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Outcome:
    """The one ending of a request (SCHEMA-REQREP-OUTCOMES)."""
    outcome: str
    reason: "str | None"
    text: str
    reached: bool
    payload: "dict | None"
    request_id: str

    @property
    def stops(self) -> bool:
        """True for ``refusal(not-allowed)`` and ``refusal(unstamped)`` only."""
        return self.outcome == "refusal" and self.reason in STOP_REASONS

    @classmethod
    def of(cls, request_id: str, outcome: str, reason: "str | None" = None,
           payload: "dict | None" = None) -> "Outcome":
        """The outcome with its fixed text; a pair outside the closed set raises KeyError."""
        if outcome == "answer":
            return cls("answer", None, "", True, payload, request_id)
        return cls(outcome, reason, TEXTS[outcome, reason], outcome != "refusal", None,
                   request_id)

    @classmethod
    def from_message(cls, msg: Any) -> "Outcome | None":
        """The outcome an answer message carries; None for a message outside the closed set.
        The text and ``reached`` are this library's constants, never the message's."""
        if not isinstance(msg, dict) or not request_id_ok(msg.get("request_id")):
            return None
        kind, reason = msg.get("outcome"), msg.get("reason")
        if kind == "answer":
            payload = msg.get("payload")
            return cls.of(msg["request_id"], "answer", payload=payload) \
                if isinstance(payload, dict) else None
        if (kind, reason) not in TEXTS:
            return None
        return cls.of(msg["request_id"], kind, reason)


@dataclass(frozen=True)
class Request:
    """A request as its owner reads it."""
    request_id: str
    stamped_by: str
    bus_id: str
    reply_to: str
    verb: str
    deadline: datetime
    payload: dict
    idem_key: "str | None" = None
    #: None: the host carries the asker and wrote the stamp. A text would name the transport
    #: connection of a request from another process (not built in this in-host core).
    arrived_via: "str | None" = None

    @property
    def stamp_verified(self) -> bool:
        return self.arrived_via is None


def _stamp_fields_ok(body: dict) -> bool:
    return (stamp_problem(body.get("stamped_by")) is None
            and isinstance(body.get("bus_id"), str)
            and STAMP_ID_RE.fullmatch(body["bus_id"]) is not None
            and isinstance(body.get("reply_to"), str))


def read_request(body: Any) -> "tuple[str, Request | None]":
    """What an owner's library reads of a request line: ``("ok", request)``, or the counter of
    why it is dropped: ``unstamped`` (no stamp of the host, or one that fails the strict
    check) or ``malformed``."""
    if not isinstance(body, dict):
        return "malformed", None
    if not _stamp_fields_ok(body):
        return "unstamped", None
    deadline = parse_utc(body.get("deadline"))
    verb, payload, key = body.get("verb"), body.get("payload"), body.get("idem_key")
    if (not request_id_ok(body.get("request_id")) or deadline is None
            or not (isinstance(verb, str) and VERB_RE.fullmatch(verb))
            or not isinstance(payload, dict)
            or not (key is None or (isinstance(key, str) and IDEM_KEY_RE.fullmatch(key)))):
        return "malformed", None
    return "ok", Request(body["request_id"], body["stamped_by"], body["bus_id"],
                         body["reply_to"], verb, deadline, payload, key)


def ask_problem(verb: Any, payload: Any, within_s: Any, request_id: Any,
                idem_key: Any) -> "str | None":
    """Why ``Asker.ask`` refuses to send, before anything is sent; None when it sends."""
    if isinstance(within_s, bool) or not isinstance(within_s, (int, float)) \
            or not 0 < within_s <= DEADLINE_AHEAD_S:
        return f"within_s {within_s!r} must be above 0 and at most 300, for example 30.0"
    if not (isinstance(verb, str) and VERB_RE.fullmatch(verb)):
        return f'verb {verb!r} is not a verb; write for example "decision_file"'
    if not request_id_ok(request_id):
        return f"request_id {request_id!r} must be 1 to 64 characters of [A-Za-z0-9_-]"
    if idem_key is not None and not (isinstance(idem_key, str) and IDEM_KEY_RE.fullmatch(idem_key)):
        return f"idem_key {idem_key!r} must be 1 to 128 characters of [A-Za-z0-9_.:-]"
    if not isinstance(payload, dict):
        return f"payload must be a JSON object, got {type(payload).__name__}"
    if json_size(payload) > PAYLOAD_MAX:
        return "payload is over 64 KiB as JSON"
    return None


def asked_message(request_id: str, deadline: datetime, verb: str, payload: dict,
                  idem_key: "str | None" = None) -> dict:
    """The request message as an asker publishes it (no field of the host's)."""
    body = {"v": V, "request_id": request_id, "deadline": utc_text(deadline), "verb": verb,
            "payload": payload}
    if idem_key is not None:
        body["idem_key"] = idem_key
    return body


# --------------------------------------------------------------------------- #
# The link of a plug-in in its own process
# --------------------------------------------------------------------------- #
class ChildLink:
    """A plug-in's connection to its host from its own process: the plug-in's private bus,
    which the runner bridges (``request_link``, given before ``start``). ``publish`` puts a
    message on a name under ``verbs/`` or ``replies/``, which goes to the host and through its
    guard; ``listen`` hears what the HOST writes on a name, never the plug-in's own messages."""

    def __init__(self, bus, reply_to: str):
        from .runner import HOST_SOURCE
        self._bus, self.reply_to, self._host = bus, reply_to, HOST_SOURCE
        self._listeners: "dict[str, Callable[[Any], None]]" = {}
        bus.on_message(self._heard)

    def publish(self, namespace: str, body: dict) -> None:
        self._bus.declare_command(namespace, keeps_value=False)
        self._bus.publish_state(namespace, body)

    def listen(self, namespace: str, callback: "Callable[[Any], None]") -> None:
        self._bus.declare_command(namespace, keeps_value=False)
        self._listeners[namespace] = callback

    def _heard(self, msg) -> None:
        callback = self._listeners.get(msg.namespace)
        if callback is not None and msg.source == self._host and msg.type.name == "STATE":
            callback(msg.value)


# --------------------------------------------------------------------------- #
# The asker's library
# --------------------------------------------------------------------------- #
class _Wait:
    __slots__ = ("event", "outcome")

    def __init__(self) -> None:
        self.event, self.outcome = threading.Event(), None


class Asker:
    """Asks a verb and waits for its ONE outcome. For a plug-in in its own process, through
    its ``request_link``; an asker inside a host may use it through the link the host gives it,
    or call ``PluginManager.request``. ``ask`` blocks its thread and must not be called from
    the thread that reads the host link: through a host's link (``HostLink``) that is the host's
    dispatch thread, and there it is refused at once (``DispatchThreadWaitRefused``)."""

    #: the wall clock (a test seam)
    wall: "Callable[[], datetime]" = staticmethod(utc_now)
    #: how often a waiting ``ask`` looks at the wall clock, in seconds of real time
    LOOK_S = 0.02

    def __init__(self, link, *, reply_grace_s: float = REPLY_GRACE_S):
        if isinstance(reply_grace_s, bool) or not isinstance(reply_grace_s, (int, float)) \
                or not 0 < reply_grace_s <= DEADLINE_AHEAD_S:
            raise ValueError(f"reply_grace_s {reply_grace_s!r} must be above 0, for example 2.0")
        self._link, self._grace = link, float(reply_grace_s)
        self._lock = threading.Lock()
        self._waiting: "dict[str, _Wait]" = {}
        self._counts = dict.fromkeys(("asked", "outcomes", "local-timeouts", "dropped-later",
                                      "unstamped", "malformed"), 0)
        link.listen(link.reply_to, self._heard)

    def ask(self, verb: str, payload: dict, *, within_s: float = WITHIN_S,
            request_id: "str | None" = None, idem_key: "str | None" = None) -> Outcome:
        """Send one request and return its one outcome. A repeat gives a NEW request_id and
        the same idem_key. Raises ValueError, before anything is sent, for a field against
        the rules or a request_id this Asker still waits on; and DispatchThreadWaitRefused,
        before anything is sent, when called on the dispatch thread of the host whose link it
        asks through (that thread alone could give the outcome, so the ask would wait for
        itself until its local timeout, with every request of the host frozen meanwhile)."""
        rid = new_request_id() if request_id is None else request_id
        problem = ask_problem(verb, payload, within_s, rid, idem_key)
        if problem is not None:
            raise ValueError(problem)
        refuse_wait = getattr(self._link, "refuse_wait", None)
        if refuse_wait is not None:            # a host's link: not on its dispatch thread
            refuse_wait(f"an ask of {verb!r} (nothing was sent)")
        deadline = to_ms(self.wall() + timedelta(seconds=within_s))
        wait = _Wait()
        with self._lock:
            if rid in self._waiting:
                raise ValueError(f"request_id {rid!r} is still waiting for its outcome")
            self._waiting[rid] = wait
            self._counts["asked"] += 1
        try:
            self._link.publish(request_namespace(verb),
                               asked_message(rid, deadline, verb, payload, idem_key))
            return self._await(rid, wait, deadline + timedelta(seconds=self._grace))
        finally:
            with self._lock:
                self._waiting.pop(rid, None)

    def _await(self, rid: str, wait: _Wait, give_up: datetime) -> Outcome:
        while not wait.event.wait(self.LOOK_S):
            if self.wall() >= give_up:
                break
        with self._lock:
            if wait.outcome is None:           # the first ending wins: this one
                wait.outcome = Outcome.of(rid, "timeout", "taken")
                self._counts["local-timeouts"] += 1
            return wait.outcome

    def _heard(self, msg: Any) -> None:
        if isinstance(msg, dict) and stamp_problem(msg.get("stamped_by")) is not None:
            self._bump("unstamped")
            return
        outcome = Outcome.from_message(msg)
        if outcome is None:
            self._bump("malformed")
            return
        with self._lock:
            wait = self._waiting.get(outcome.request_id)
            if wait is None or wait.outcome is not None:
                self._counts["dropped-later"] += 1
                return
            wait.outcome = outcome
            self._counts["outcomes"] += 1
        wait.event.set()

    def _bump(self, name: str) -> None:
        with self._lock:
            self._counts[name] += 1

    def counts(self) -> "dict[str, int]":
        """The library's own counts; never sent to the host."""
        with self._lock:
            return dict(self._counts)


# --------------------------------------------------------------------------- #
# The owner's base class
# --------------------------------------------------------------------------- #
class Owner:
    """The handler of ONE verb, in a child, in a plug-in inside the host, and for a verb of
    ``host_verbs``. Subclass it, set ``verb`` and write ``handle``: its object is the answer
    (at most 64 KiB as JSON), a raise is the ``error``. ``handle`` is called for one request
    at a time, in the order the host wrote them. A request whose deadline has passed before its
    ``handle`` starts is dropped and counted ``expired`` (the host has ended it); one that has
    started may finish. So the requests that wait are only those the host still holds pending,
    bounded by its limits. It keeps no record by which to know a repeat: how a repeat is
    harmless is the verb's to say. Give it ``link`` here, or let the host bind it
    (``RequestHost.register_owner``). Its worker thread starts with the first request and ends only
    at :meth:`close`: the host closes the owners given to ``register_owner``, and an in-process
    plug-in that makes one closes it in its own ``stop``."""

    verb: str = ""

    def __init__(self, link=None):
        if not (isinstance(self.verb, str) and VERB_RE.fullmatch(self.verb)):
            raise ValueError(f'Owner.verb {self.verb!r} is not a verb; write for example '
                             '"decision_file"')
        self._link = None
        self._queue: "deque[Request]" = deque()
        self._ready = threading.Condition(threading.Lock())   # guards the queue and _closed
        self._closed = False
        self._lock = threading.Lock()
        self._counts = dict.fromkeys(("taken", "handled", "handler-raised", "answer-too-large",
                                      "unstamped", "malformed", "expired"), 0)
        self._worker: "threading.Thread | None" = None
        self._now: "Callable[[], datetime]" = utc_now   # the clock a deadline is read against
        if link is not None:
            self.bind(link)

    def bind(self, link) -> None:
        """Listen for the requests of ``verb`` on ``link``."""
        self._link = link
        self._now = getattr(link, "wall", utc_now)      # the host's, for an owner inside it
        link.listen(request_namespace(self.verb), self.take)

    def take(self, body: Any) -> None:
        """A request line from the host: checked, then queued for ``handle`` (never run here)."""
        why, request = read_request(body)
        if request is None:
            self._bump(why)
            return
        now = self._now()
        with self._ready:
            if self._closed:
                return
            self._bump("taken")
            waiting = len(self._queue)
            self._queue = deque(r for r in self._queue if r.deadline > now)
            self._bump("expired", waiting - len(self._queue))
            self._queue.append(request)
            self._ready.notify()
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, daemon=True,
                                                name=f"owner-{self.verb}")
                self._worker.start()

    def handle(self, request: Request) -> dict:
        raise NotImplementedError("an Owner subclass writes handle(request) -> dict")

    def close(self) -> None:
        """End the worker at once: the requests that wait are dropped (the host ends them); a
        ``handle`` that runs may finish, and nothing runs after it."""
        with self._ready:
            self._closed = True
            self._queue.clear()
            self._ready.notify_all()

    def counts(self) -> "dict[str, int]":
        """The library's own counts (``handler-raised`` among them); never sent to the host."""
        with self._lock:
            return dict(self._counts)

    def _work(self) -> None:
        """The owner's one worker: one request at a time, in the order the host wrote them. A
        failure of one (its answer could not be published) is logged and the next runs."""
        while (request := self._next()) is not None:
            try:
                self._run(request)
            except Exception:                 # noqa: BLE001 - one request never ends the worker
                logger.exception("Owner of %r: request %s failed", self.verb, request.request_id)

    def _next(self) -> "Request | None":
        """The next request whose deadline has not passed; None once closed."""
        with self._ready:
            while not self._closed:
                if not self._queue:
                    self._ready.wait()
                elif (request := self._queue.popleft()).deadline > self._now():
                    return request
                else:
                    self._bump("expired")
            return None

    def _run(self, request: Request) -> None:
        try:
            result = self.handle(request)
        except Exception:                     # noqa: BLE001 - a raise is the owner's error
            self._bump("handler-raised")
            self._send(request, "error")
            return
        finally:
            self._bump("handled")
        if not isinstance(result, dict) or json_size(result) > PAYLOAD_MAX:
            self._bump("answer-too-large")
            self._send(request, "error")
            return
        self._send(request, "answer", result)

    def _send(self, request: Request, outcome: str, payload: "dict | None" = None) -> None:
        msg = {"v": V, "request_id": request.request_id, "to": request.stamped_by,
               "verb": request.verb, "outcome": outcome}
        if payload is not None:
            msg["payload"] = payload
        self._link.publish(request.reply_to, msg)

    def _bump(self, name: str, by: int = 1) -> None:
        with self._lock:
            self._counts[name] += by


def __getattr__(name: str) -> Any:
    """``RequestHost`` and ``HostLink`` live in ``compose_plugins.reqhost``, which imports this
    module; they are read from there on first use."""
    if name in ("RequestHost", "HostLink"):
        from . import reqhost
        return getattr(reqhost, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = ["ASKER_FIELDS", "Asker", "ChildLink", "DEADLINE_AHEAD_S", "FAILED_TEXT",
           "HOST_FIELDS", "HostLink", "MESSAGE_MAX", "Outcome", "Owner", "PAYLOAD_MAX",
           "REPLY_GRACE_S", "REQUEST_QUEUE_BYTES", "REQUEST_QUEUE_LIMIT", "Request",
           "RequestHost", "STAMP_KINDS", "STOP_REASONS", "TEXTS", "VERBS_MAX", "WITHIN_S",
           "asked_message", "field_problem", "parse_utc", "read_request", "reply_namespace",
           "request_namespace", "stamp_problem", "utc_text", "verb_of"]
