"""The media lane's bus side (spec 108, [SPEC:BUS-MEDIA-LANE]).

* ``MediaDescriptor`` / ``MediaDescriptorError``: the stream description of
  IF-MEDIA-STREAM-DESCRIPTION and IF-MEDIA-VARIANT, parsed strictly (CMP-MEDIA-DESCRIPTOR).
* ``DescriptionPublisher`` / ``publish_description``: the description as retained STATE, at
  start, every 5 seconds and at once on a change (REQ-MEDIA-DESCRIPTION-PUBLICATION).
* ``DescriptionReader``: a subscriber's side of it; a refused description is written to the log,
  naming the key and the rule, once for each distinct (field, rule) of its refusals
  (REQ-MEDIA-DESCRIPTION-PUBLICATION).
* ``Envelope`` / ``VariantChoice`` / ``choose_variant``: the leaf's choice (CMP-MEDIA-VARIANT-CHOOSER).
* ``DemandPublisher`` / ``DemandTracker`` / ``parse_demand``: demand records (IF-MEDIA-DEMAND,
  CMP-MEDIA-DEMAND-HELPER), over the bus's public publish and pattern subscribe.
* ``MediaHealth``: every counter of the app's lanes, subscriptions, demand trackers, description
  readers and relays, and a refused route's start state, in the owning app's health state
  (``<app>/health/media``, or ``<app>/health/media/<name>`` for one of several owners in an app,
  such as a relay).

Malformed network input (a description, a demand record) never raises anything but
``MediaDescriptorError``: ``parse_demand`` answers None.

The frames themselves are ``composebus.media`` and ``composeio.media_lane_mqtt``. A bus that
never uses the media lane never imports this module.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import math
import re
import threading
import time
import unicodedata
from typing import Any, Callable, Dict, Iterable, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

from composebus.media import ID_PATTERN, check_id
from composebus.namespace import Scope
from composebus.tick import start_tick_thread

logger = logging.getLogger("composeio.media")

SCHEMA = "composeio.media/1"
MAX_DESCRIPTION_BYTES = 4096
MAX_DEMAND_BYTES = 256
MAX_VARIANTS = 8
CODECS = ("jpeg", "h264")
TRANSPORT_KINDS = ("bus", "http-mjpeg", "rtsp")
URL_SCHEMES = {"http-mjpeg": ("http", "https"), "rtsp": ("rtsp", "rtsps")}
MAX_URL_CHARS = 512
#: Query keys a URL may not carry, compared without case (the writer's list, [A] in the spec).
URL_QUERY_DENY = frozenset({"password", "passwd", "pwd", "secret", "token", "apikey",
                            "api_key", "access_token", "auth", "key", "user", "username",
                            "login"})
#: CFG-MEDIA-DEFAULTS
REFRESH_S = 5.0
LAPSE_S = 15.0
_POLL_S = 0.25
_TEXT_CAP = 65536
#: The longest line a DescriptionReader writes to the log.
MAX_LOG_LINE_CHARS = 500

_TOP_KEYS = ("schema", "live", "variants", "updated_at")
_VARIANT_KEYS = ("id", "codec", "width", "height", "max_fps", "max_frame_bytes", "transport")
_BROKER = re.compile(r"([A-Za-z0-9.-]{1,253})(?::([0-9]{1,5}))?")
_SUBSCRIBER_ID = re.compile(r"[a-z0-9_-]{1,32}")


class MediaDescriptorError(ValueError):
    """A description refused, naming the key and the rule. ``field`` is the key (a path such as
    ``variants[0].width``, or ``description`` for the value as a whole) and ``rule`` a short
    fixed name of the rule it broke (``finite-number``, ``unknown-key`` ...). Two refusals with
    the same ``field`` and ``rule`` are one fault, whatever values their messages quote."""

    def __init__(self, message: str, *, field: str = "description", rule: str = "malformed"):
        super().__init__(message)
        self.field, self.rule = field, rule


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=True)


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise MediaDescriptorError(f"duplicate key {_short(k)} in the JSON text",
                                       field="description", rule="duplicate-key")
        out[k] = v
    return out


def _text(where: str, v) -> str:
    if not isinstance(v, str):
        raise MediaDescriptorError(f"{where} must be a string, got {_short(v)}", field=where,
                                   rule="string")
    if any(unicodedata.category(ch) == "Cc" for ch in v):
        raise MediaDescriptorError(f"{where} holds a control character", field=where,
                                   rule="control-character")
    return v


def _int(where: str, v, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise MediaDescriptorError(f"{where} must be an integer from {lo} to {hi}, "
                                   f"got {_short(v)}", field=where, rule="integer-range")
    return v


def _finite(v) -> bool:
    """A number that is finite as a float (an int too large for a float is not)."""
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _number(where: str, v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v):
        raise MediaDescriptorError(f"{where} must be a finite number, got {_short(v)}",
                                   field=where, rule="finite-number")
    return v


def _short(v) -> str:
    """``repr(v)`` cut to 80 characters; an integer over 64 bits is named by its size."""
    if isinstance(v, int) and not isinstance(v, bool) and v.bit_length() > 64:
        return f"an integer of {v.bit_length()} bits"
    text = repr(v)
    return text if len(text) <= 80 else text[:77] + "..."


def _keys(where: str, obj: dict, allowed: Iterable[str], required: Iterable[str]) -> None:
    allowed = tuple(allowed)
    for k in obj:
        if k not in allowed:
            raise MediaDescriptorError(f"{where}: unknown key {_short(k)} (allowed: "
                                       f"{list(allowed)})", field=where, rule="unknown-key")
    for k in required:
        if k not in obj:
            raise MediaDescriptorError(f"{where}: missing key {k!r}", field=where,
                                       rule="missing-key")


def _check_url(where: str, url, schemes: Tuple[str, ...]) -> str:
    _text(where, url)
    if len(url) > MAX_URL_CHARS:
        raise MediaDescriptorError(f"{where} is {len(url)} characters, over {MAX_URL_CHARS}",
                                   field=where, rule="url-length")
    if "#" in url:
        raise MediaDescriptorError(f"{where} has a fragment", field=where, rule="url-fragment")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        raise MediaDescriptorError(f"{where} is not a URL: {exc}", field=where,
                                   rule="url") from None
    if parts.scheme.lower() not in schemes:
        raise MediaDescriptorError(f"{where} scheme {parts.scheme!r} is not one of "
                                   f"{list(schemes)}", field=where, rule="url-scheme")
    if "@" in parts.netloc:
        raise MediaDescriptorError(f"{where} has a user or password part", field=where,
                                   rule="url-login")
    if not host:
        raise MediaDescriptorError(f"{where} has no host", field=where, rule="url-host")
    try:
        parts.port
    except ValueError as exc:
        raise MediaDescriptorError(f"{where} has a bad port: {exc}", field=where,
                                   rule="url-port") from None
    for k, _ in parse_qsl(parts.query, keep_blank_values=True):
        if k.lower() in URL_QUERY_DENY:
            raise MediaDescriptorError(f"{where} has the query key {k!r}, which may hold a "
                                       f"secret", field=where, rule="url-query-key")
    return url


def _check_broker(where: str, broker) -> str:
    _text(where, broker)
    if "@" in broker:
        raise MediaDescriptorError(f"{where} holds '@' (a login is never in a description)",
                                   field=where, rule="broker-login")
    m = _BROKER.fullmatch(broker)
    if m is None:
        raise MediaDescriptorError(f"{where} must be host or host:port, got {_short(broker)}",
                                   field=where, rule="broker")
    if m.group(2) is not None and not 1 <= int(m.group(2)) <= 65535:
        raise MediaDescriptorError(f"{where} port {m.group(2)} is not 1 to 65535", field=where,
                                   rule="broker-port")
    return broker


@dataclasses.dataclass(frozen=True)
class VariantTransport:
    kind: str
    lane: Optional[str] = None
    broker: Optional[str] = None
    url: Optional[str] = None

    @classmethod
    def parse(cls, where: str, obj) -> "VariantTransport":
        if not isinstance(obj, dict):
            raise MediaDescriptorError(f"{where} must be an object, got {_short(obj)}",
                                       field=where, rule="object")
        if "kind" not in obj:
            raise MediaDescriptorError(f"{where}: missing key 'kind'", field=where,
                                       rule="missing-key")
        kind = _text(f"{where}.kind", obj["kind"])
        if kind not in TRANSPORT_KINDS:
            raise MediaDescriptorError(f"{where}.kind {_short(kind)} is not one of "
                                       f"{list(TRANSPORT_KINDS)}; the variant is invalid",
                                       field=f"{where}.kind", rule="transport-kind")
        if kind == "bus":
            _keys(where, obj, ("kind", "lane", "broker"), ("lane",))
            lane = _text(f"{where}.lane", obj["lane"])
            if not ID_PATTERN.fullmatch(lane):
                raise MediaDescriptorError(f"{where}.lane must match [a-z][a-z0-9_]{{0,31}}",
                                           field=f"{where}.lane", rule="id-pattern")
            broker = obj.get("broker")
            if "broker" in obj:
                broker = _check_broker(f"{where}.broker", broker)
            return cls(kind, lane=lane, broker=broker)
        _keys(where, obj, ("kind", "url"), ("url",))
        return cls(kind, url=_check_url(f"{where}.url", obj["url"], URL_SCHEMES[kind]))

    def to_json(self) -> dict:
        if self.kind == "bus":
            out = {"kind": self.kind, "lane": self.lane}
            if self.broker is not None:
                out["broker"] = self.broker
            return out
        return {"kind": self.kind, "url": self.url}


@dataclasses.dataclass(frozen=True)
class MediaVariant:
    id: str
    codec: str
    width: int
    height: int
    max_fps: float
    max_frame_bytes: int
    transport: VariantTransport

    @classmethod
    def parse(cls, where: str, obj) -> "MediaVariant":
        if not isinstance(obj, dict):
            raise MediaDescriptorError(f"{where} must be an object, got {_short(obj)}",
                                       field=where, rule="object")
        _keys(where, obj, _VARIANT_KEYS, _VARIANT_KEYS)
        vid = _text(f"{where}.id", obj["id"])
        if not ID_PATTERN.fullmatch(vid):
            raise MediaDescriptorError(f"{where}.id must match [a-z][a-z0-9_]{{0,31}}, "
                                       f"got {_short(vid)}", field=f"{where}.id",
                                       rule="id-pattern")
        codec = _text(f"{where}.codec", obj["codec"])
        if codec not in CODECS:
            raise MediaDescriptorError(f"{where}.codec {_short(codec)} is not one of "
                                       f"{list(CODECS)}", field=f"{where}.codec", rule="codec")
        fps = _number(f"{where}.max_fps", obj["max_fps"])
        if not 0 < fps <= 240:
            raise MediaDescriptorError(f"{where}.max_fps must be above 0 and at most 240, "
                                       f"got {fps!r}", field=f"{where}.max_fps",
                                       rule="number-range")
        return cls(vid, codec, _int(f"{where}.width", obj["width"], 1, 16384),
                   _int(f"{where}.height", obj["height"], 1, 16384), fps,
                   _int(f"{where}.max_frame_bytes", obj["max_frame_bytes"], 1, 16777216),
                   VariantTransport.parse(f"{where}.transport", obj["transport"]))

    def to_json(self) -> dict:
        return {"id": self.id, "codec": self.codec, "width": self.width,
                "height": self.height, "max_fps": self.max_fps,
                "max_frame_bytes": self.max_frame_bytes, "transport": self.transport.to_json()}


def _description_text(obj):
    """``parse``'s first step: UTF-8 bytes become text; any other input is passed on."""
    if isinstance(obj, (bytes, bytearray)):
        try:
            return bytes(obj).decode("utf-8")
        except UnicodeDecodeError:
            raise MediaDescriptorError("description: not UTF-8", field="description",
                                       rule="utf-8") from None
    return obj


def _description_object(obj) -> dict:
    """``parse``'s second step: text is read as JSON (bounded, no duplicate keys); the result
    must be a JSON object."""
    if isinstance(obj, str):
        if len(obj) > _TEXT_CAP:
            raise MediaDescriptorError(f"description: text of {len(obj)} characters",
                                       field="description", rule="size")
        try:
            obj = json.loads(obj, object_pairs_hook=_no_duplicates)
        except MediaDescriptorError:
            raise
        except ValueError as exc:
            raise MediaDescriptorError(f"description: not JSON ({exc})", field="description",
                                       rule="json") from None
    if not isinstance(obj, dict):
        raise MediaDescriptorError(f"description must be a JSON object, got {_short(obj)}",
                                   field="description", rule="object")
    return obj


def _check_description_size(obj: dict) -> None:
    """The compact JSON of the description is at most MAX_DESCRIPTION_BYTES."""
    try:
        size = len(_compact(obj).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise MediaDescriptorError(f"description: not JSON-shaped ({str(exc)[:200]})",
                                   field="description", rule="json") from None
    if size > MAX_DESCRIPTION_BYTES:
        raise MediaDescriptorError(f"description: compact JSON is {size} bytes, over the "
                                   f"limit of {MAX_DESCRIPTION_BYTES}",
                                   field="description", rule="size")


def _check_top(obj: dict) -> None:
    """``schema`` first, then the top-level keys, then ``live``. The text as a whole is judged before
    this (size, JSON, duplicate keys); then a schema other than SCHEMA is refused before any key is
    looked at, so a later version with new keys is named so. A missing schema is a missing key."""
    if "schema" in obj and obj["schema"] != SCHEMA:
        raise MediaDescriptorError(f"schema must be exactly {SCHEMA!r}, got "
                                   f"{_short(obj['schema'])}; the stream is unsupported",
                                   field="schema", rule="schema")
    _keys("description", obj, _TOP_KEYS, _TOP_KEYS)
    if not isinstance(obj["live"], bool):
        raise MediaDescriptorError(f"live must be true or false, got {_short(obj['live'])}",
                                   field="live", rule="boolean")


def _parse_variants(raw) -> Tuple[MediaVariant, ...]:
    """1 to MAX_VARIANTS variants, each parsed, with unique ids."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_VARIANTS:
        n = len(raw) if isinstance(raw, list) else type(raw).__name__
        raise MediaDescriptorError(f"variants must be an array of 1 to {MAX_VARIANTS} "
                                   f"items, got {n}", field="variants", rule="variants")
    variants = tuple(MediaVariant.parse(f"variants[{i}]", v) for i, v in enumerate(raw))
    seen = set()
    for i, v in enumerate(variants):
        if v.id in seen:
            raise MediaDescriptorError(f"variants[{i}].id {v.id!r} is not unique",
                                       field=f"variants[{i}].id", rule="unique-id")
        seen.add(v.id)
    return variants


@dataclasses.dataclass(frozen=True)
class MediaDescriptor:
    """A validated stream description. ``parse`` refuses anything IF-MEDIA-STREAM-DESCRIPTION
    and IF-MEDIA-VARIANT do not allow and never returns a partly valid object."""
    schema: str
    live: bool
    variants: Tuple[MediaVariant, ...]
    updated_at: float

    @classmethod
    def parse(cls, obj) -> "MediaDescriptor":
        """The description ``obj`` (a dict, JSON text, UTF-8 bytes or a MediaDescriptor, which is
        checked like the JSON it gives) validated, or
        MediaDescriptorError naming the key and the rule. Nothing else is ever raised: input
        that breaks the parser some other way (a nesting too deep for it, say) is refused as
        malformed, naming the error."""
        try:
            return cls._parse(obj)
        except MediaDescriptorError:
            raise
        except Exception as exc:          # noqa: BLE001 - network input: one error type only
            raise MediaDescriptorError(f"description: malformed ({type(exc).__name__}: "
                                       f"{str(exc)[:200]})", field="description",
                                       rule="malformed") from None

    @classmethod
    def _parse(cls, obj) -> "MediaDescriptor":
        """The steps of ``parse``, in order: decode the input, bound its size, check the top
        keys, parse the variants, read ``updated_at``."""
        if isinstance(obj, MediaDescriptor):
            obj = obj.to_json()         # built by hand, it is checked like any other
        obj = _description_object(_description_text(obj))
        _check_description_size(obj)
        _check_top(obj)
        variants = _parse_variants(obj["variants"])
        updated_at = _number("updated_at", obj["updated_at"])
        if updated_at < 0:
            raise MediaDescriptorError(f"updated_at must be at least 0, got {updated_at!r}",
                                       field="updated_at", rule="number-range")
        return cls(SCHEMA, obj["live"], variants, updated_at)

    def to_json(self) -> dict:
        return {"schema": self.schema, "live": self.live,
                "variants": [v.to_json() for v in self.variants],
                "updated_at": self.updated_at}

    def variant(self, variant_id: str) -> Optional[MediaVariant]:
        return next((v for v in self.variants if v.id == variant_id), None)

    def bus_variant_ids(self) -> frozenset:
        return frozenset(v.id for v in self.variants if v.transport.kind == "bus")


# --------------------------------------------------------------------------- #
# Publication
# --------------------------------------------------------------------------- #

def _declare(bus, namespace: str, interval_s: float) -> None:
    """Declare ``namespace`` periodic, and hand its interval to the bus's transports now.

    The kernel hands the declared cadences to its transports ONCE, at ``bus.start()``; a name
    declared later (a demand record, usually) would keep MQTT's 24 h retained horizon. Handed
    here, MQTTTransport's MQTT 5 message expiry (3 x the interval) drops a record nobody
    refreshes at the broker after 15 s. A transport
    without the method ignores it, as the kernel's own hand-off does."""
    bus.register_namespace(namespace, "json", scope=Scope.GLOBAL, refresh_interval=interval_s)
    for scope_class in ("local", "global", "remote"):
        for connector in bus.connectors(scope_class):
            declare = getattr(connector, "declare_refresh_intervals", None)
            if declare is not None:
                declare({namespace: interval_s})


def publish_description(bus, namespace: str, descriptor, *, source: str = "") -> MediaDescriptor:
    """Validate ``descriptor`` and publish it once, as given, as retained STATE. A description
    that would be refused raises MediaDescriptorError and nothing is published."""
    d = MediaDescriptor.parse(descriptor)
    if namespace not in bus.namespaces:
        _declare(bus, namespace, REFRESH_S)
    bus.publish_state(namespace, d.to_json(), source=source)
    return d


@dataclasses.dataclass(frozen=True)
class _PeriodicOptions:
    """The optional settings of a republished record: ``interval_s`` (5, CFG-MEDIA-DEFAULTS),
    ``wall`` (unix seconds, default ``time.time``), ``monotonic`` (default ``time.monotonic``)
    and ``source`` (the publisher's source name, default "")."""
    interval_s: float = REFRESH_S
    wall: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    source: str = ""


@dataclasses.dataclass(frozen=True)
class DescriptionPublisherOptions(_PeriodicOptions):
    """The optional settings of a ``DescriptionPublisher``: ``interval_s``, ``wall``,
    ``monotonic`` and ``source``, as ``_PeriodicOptions`` gives them."""


@dataclasses.dataclass(frozen=True)
class DemandPublisherOptions(_PeriodicOptions):
    """The optional settings of a ``DemandPublisher``: ``interval_s``, ``wall``, ``monotonic``
    and ``source``, as ``_PeriodicOptions`` gives them."""


class _Periodic:
    """A record republished every ``interval_s`` by ``poll()`` (on a tick thread, or called by
    a test that drives a fake clock)."""

    def __init__(self, interval_s: float, monotonic: Callable[[], float], name: str):
        self._interval = interval_s
        self._mono = monotonic
        self._name = name
        self._lock = threading.RLock()
        self._last: Optional[float] = None
        self._running = False
        self._stop = threading.Event()

    def start(self, *, run_thread: bool = True):
        with self._lock:
            self._running = True
            self._publish()
        if run_thread:
            self._stop.clear()
            start_tick_thread(self._name, min(_POLL_S, self._interval), self.poll,
                              stop=self._stop)
        return self

    def poll(self) -> None:
        with self._lock:
            if self._running and (self._last is None
                                  or self._mono() - self._last >= self._interval - 1e-9):
                self._publish()

    def _publish(self) -> None:
        self._last = self._mono()
        self._send()

    def stop(self) -> None:
        with self._lock:
            self._running = False
        self._stop.set()

    def _send(self) -> None:        # pragma: no cover - overridden
        raise NotImplementedError


class DescriptionPublisher(_Periodic):
    """A producer's description: validated at construction, published at ``start()``, every
    ``interval_s`` (5) and at once when ``live`` or any variant changes; ``updated_at`` is the
    wall time of each publish."""

    def __init__(self, bus, namespace: str, descriptor, *,
                 options: Optional[DescriptionPublisherOptions] = None):
        o = options if options is not None else DescriptionPublisherOptions()
        self._d = MediaDescriptor.parse(descriptor)
        super().__init__(o.interval_s, o.monotonic, "media-description")
        self.bus, self.namespace, self._wall, self._source = bus, namespace, o.wall, o.source
        _declare(bus, namespace, o.interval_s)

    @property
    def descriptor(self) -> MediaDescriptor:
        return self._d

    def _send(self) -> None:
        # validated before it is kept: a clock giving a bad time is refused, nothing is sent
        self._d = MediaDescriptor.parse(dataclasses.replace(self._d,
                                                            updated_at=float(self._wall())))
        publish_description(self.bus, self.namespace, self._d, source=self._source)

    def update(self, descriptor) -> None:
        new = MediaDescriptor.parse(descriptor)
        with self._lock:
            changed = (new.live, new.variants) != (self._d.live, self._d.variants)
            self._d = new
            if changed and self._running:
                self._publish()

    def set_live(self, live: bool) -> None:
        self.update(dataclasses.replace(self._d, live=bool(live)))


# --------------------------------------------------------------------------- #
# The choice of variant
# --------------------------------------------------------------------------- #

@dataclasses.dataclass(frozen=True)
class Envelope:
    """What a subscriber can realize. ``transports`` is from bus, http-mjpeg, rtsp."""
    codecs: frozenset
    max_width: int
    max_height: int
    max_fps: float
    max_frame_bytes: int
    transports: frozenset

    def __post_init__(self):
        object.__setattr__(self, "codecs", frozenset(self.codecs))
        object.__setattr__(self, "transports", frozenset(self.transports))


@dataclasses.dataclass(frozen=True)
class VariantChoice:
    variant: Optional[MediaVariant]
    rejected: Tuple[Tuple[str, str], ...]


def _first_broken_rule(v: MediaVariant, e: Envelope) -> Optional[str]:
    if v.codec not in e.codecs:
        return "codec"
    if v.transport.kind not in e.transports:
        return "transport"
    for rule, have, limit in (("width", v.width, e.max_width), ("height", v.height, e.max_height),
                              ("max_fps", v.max_fps, e.max_fps),
                              ("max_frame_bytes", v.max_frame_bytes, e.max_frame_bytes)):
        if have > limit:
            return rule
    return None


def choose_variant(descriptor: MediaDescriptor, envelope: Envelope) -> VariantChoice:
    """The fitting variant with the largest area, then the highest max_fps, then the earliest;
    or ``variant`` None (unsupported). Never a variant that does not fit. ``rejected`` holds
    each other variant with the first rule it broke, or ``outranked`` for one that fit and
    lost. It reads no ``live``: the caller does."""
    fits, rejected = [], []
    for i, v in enumerate(descriptor.variants):
        rule = _first_broken_rule(v, envelope)
        if rule is None:
            fits.append((v.width * v.height, v.max_fps, -i, v))
        else:
            rejected.append((v.id, rule))
    if not fits:
        return VariantChoice(None, tuple(rejected))
    best = max(fits, key=lambda f: f[:3])[3]
    rejected += [(f[3].id, "outranked") for f in fits if f[3] is not best]
    order = {v.id: i for i, v in enumerate(descriptor.variants)}
    return VariantChoice(best, tuple(sorted(rejected, key=lambda r: order[r[0]])))


# --------------------------------------------------------------------------- #
# Demand
# --------------------------------------------------------------------------- #

def demand_namespace(stream_namespace: str, subscriber_id: str) -> str:
    return f"{stream_namespace}/demand/{subscriber_id}"


def parse_demand(value) -> Optional[Tuple[str, float]]:
    """(variant, until) of a well-formed IF-MEDIA-DEMAND record, else None."""
    if not isinstance(value, dict) or set(value) != {"variant", "until"}:
        return None
    variant, until = value["variant"], value["until"]
    if not isinstance(variant, str) or not ID_PATTERN.fullmatch(variant):
        return None
    if (isinstance(until, bool) or not isinstance(until, (int, float))
            or not _finite(until) or until < 0):
        return None
    try:
        if len(_compact(value).encode("utf-8")) > MAX_DEMAND_BYTES:
            return None
    except (TypeError, ValueError):
        return None
    return variant, float(until)


class DemandPublisher(_Periodic):
    """A subscriber's demand record for one bus-lane variant: published at ``start()`` and
    every ``interval_s`` (5) while it watches; ``until`` is the publish time plus 15. A clock
    that gives a negative or non-finite time is refused (``ValueError``): nothing is sent.

    ``stop()`` stops publishing (a clean stop does nothing else): the record lapses at the
    producer 15 seconds after its last arrival, and MQTT's message expiry, 3 x the declared
    5 s, drops the retained copy at the broker at the same time (a stop sends no zero-length
    clear: one cannot pass ``MQTTTransport._on_message``)."""

    def __init__(self, bus, stream_namespace: str, subscriber_id: str, variant: str, *,
                 options: Optional[DemandPublisherOptions] = None):
        o = options if options is not None else DemandPublisherOptions()
        if not isinstance(subscriber_id, str) or not _SUBSCRIBER_ID.fullmatch(subscriber_id):
            raise ValueError(f"subscriber_id must be 1 to 32 characters from [a-z0-9_-], "
                             f"got {subscriber_id!r}")
        check_id("variant", variant)
        super().__init__(o.interval_s, o.monotonic, "media-demand")
        self.bus, self.variant, self._wall, self._source = bus, variant, o.wall, o.source
        self.namespace = demand_namespace(stream_namespace, subscriber_id)
        _declare(bus, self.namespace, o.interval_s)

    def _send(self) -> None:
        now = float(self._wall())
        if not math.isfinite(now) or now < 0:
            raise ValueError(f"wall must give a finite time of 0 or more, got {now!r}")
        self.bus.publish_state(self.namespace, {"variant": self.variant, "until": now + LAPSE_S},
                               source=self._source)


class DemandTracker:
    """A producer's view of the demand records under ``<stream namespace>/demand/``. A record
    is live for 15 seconds from its ARRIVAL on this producer's monotonic clock (``until`` is
    not trusted across clocks). A record that is malformed, or names no bus-lane variant of
    the description, is ignored and counted in ``ignored_demand``; ``counters()`` gives it and
    ``skipped_no_demand``."""

    def __init__(self, bus, stream_namespace: str, descriptor, *, lapse_s: float = LAPSE_S,
                 monotonic: Callable[[], float] = time.monotonic):
        self.bus = bus
        self._prefix = f"{stream_namespace}/demand/"
        self._pattern = self._prefix + "*"
        self._lapse = lapse_s
        self._mono = monotonic
        self._lock = threading.Lock()
        self._records: Dict[str, Tuple[str, float]] = {}
        self._bus_variants = MediaDescriptor.parse(descriptor).bus_variant_ids()
        self.ignored_demand = 0
        self.skipped_no_demand = 0
        bus.subscribe_pattern(self._pattern, self._on_record)

    def set_descriptor(self, descriptor) -> None:
        with self._lock:
            self._bus_variants = MediaDescriptor.parse(descriptor).bus_variant_ids()

    def _on_record(self, name: str, value: Any, old: Any) -> None:
        sid = name[len(self._prefix):]
        rec = parse_demand(value)
        with self._lock:
            if (not _SUBSCRIBER_ID.fullmatch(sid) or rec is None
                    or rec[0] not in self._bus_variants):
                self.ignored_demand += 1
                return
            self._records[sid] = (rec[0], self._mono())

    def wanted(self, variant_id: str) -> bool:
        """At least one live record names ``variant_id``."""
        now = self._mono()
        with self._lock:
            return any(v == variant_id and now - t < self._lapse
                       for v, t in self._records.values())

    def gate(self, variant_id: str) -> bool:
        """``wanted``, counting ``skipped_no_demand`` when it is not: call once per frame
        the source offers."""
        ok = self.wanted(variant_id)
        if not ok:
            with self._lock:
                self.skipped_no_demand += 1
        return ok

    def counters(self) -> Dict[str, int]:
        with self._lock:
            return {"skipped_no_demand": self.skipped_no_demand,
                    "ignored_demand": self.ignored_demand}

    def close(self) -> None:
        self.bus.unsubscribe_pattern(self._pattern, self._on_record)


class DescriptionReader:
    """A subscriber's side of a stream description (REQ-MEDIA-DESCRIPTION-PUBLICATION).

    ``descriptor`` is the last description it accepted, or None. A description it refuses is
    written to the log as WARNING, the namespace and the ``MediaDescriptorError`` message
    (which names the key and the rule), ONCE FOR EACH DISTINCT FAULT: the first refusal of each
    (field, rule) since a description was last accepted. So a producer that republishes one
    bad description every 5 seconds is logged once, even when the bad value changes with each
    publish (an ``updated_at`` that is not a number, say); a new fault is logged, and so is the
    same fault after a good description. The line is at most 500 characters. Every refusal is
    counted. ``on_change(descriptor)`` is called with each accepted description."""

    def __init__(self, bus, namespace: str, *,
                 on_change: Optional[Callable[[MediaDescriptor], None]] = None):
        self.bus, self.namespace, self._on_change = bus, namespace, on_change
        self._lock = threading.Lock()
        self._descriptor: Optional[MediaDescriptor] = None
        self._logged: set = set()              # (field, rule) logged since the last accepted
        self._closed = False
        self._counts = {"descriptions_accepted": 0, "descriptions_refused": 0}
        bus.subscribe_pattern(namespace, self._on_value)

    @property
    def descriptor(self) -> Optional[MediaDescriptor]:
        with self._lock:
            return self._descriptor

    def _on_value(self, name: str, value: Any, old: Any) -> None:
        if self._closed:
            return
        try:
            d = MediaDescriptor.parse(value)
        except MediaDescriptorError as exc:
            fault = (exc.field, exc.rule)
            with self._lock:
                self._counts["descriptions_refused"] += 1
                new = fault not in self._logged
                self._logged.add(fault)
            if new:
                line = f"media description on {name} refused: {exc}"
                if len(line) > MAX_LOG_LINE_CHARS:
                    line = line[:MAX_LOG_LINE_CHARS - 3] + "..."
                logger.warning("%s", line)
            return
        with self._lock:
            self._counts["descriptions_accepted"] += 1
            self._descriptor = d
            self._logged.clear()
        if self._on_change is not None:
            self._on_change(d)

    def counters(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def close(self) -> None:
        self._closed = True
        self.bus.unsubscribe_pattern(self.namespace, self._on_value)


# --------------------------------------------------------------------------- #
# Health
# --------------------------------------------------------------------------- #

class MediaHealth:
    """The media counters of one app as STATE on ``<app>/health/media``: each lane's
    ``counters()``, each subscription's counters with ``stalled`` and ``last_age_ms``, each
    demand tracker's, description reader's and relay's ``counters()``, and every refused route
    with its reason (LOOP-MEDIA-SUBSCRIPTION-COUNTERS, LOOP-MEDIA-ROUTE-REFUSED).
    The app registers what it owns; a ``MediaRelay`` registers its own and starts this.

    The record is ``<app>/health/media``, or ``<app>/health/media/<name>`` when ``name`` is
    given: each owner of its own record in one app (each relay, under its lane and variant)
    publishes under its own name, so no owner's record replaces another's."""

    _KINDS = ("lanes", "subscriptions", "trackers", "readers", "relays")

    def __init__(self, bus, app: str, *, name: Optional[str] = None):
        self.bus = bus
        self.namespace = f"{app}/health/media" + (f"/{name}" if name else "")
        self._lock = threading.Lock()
        self._parts: Dict[str, Dict[str, Any]] = {k: {} for k in self._KINDS}
        self._refused: list = []
        self._stop = threading.Event()

    def _add(self, kind: str, name: str, obj) -> None:
        with self._lock:
            self._parts[kind][name] = obj

    def add_lane(self, name: str, lane) -> None:
        self._add("lanes", name, lane)

    def add_subscription(self, name: str, sub) -> None:
        self._add("subscriptions", name, sub)

    def add_tracker(self, name: str, tracker) -> None:
        self._add("trackers", name, tracker)

    def add_reader(self, name: str, reader) -> None:
        self._add("readers", name, reader)

    def add_relay(self, name: str, relay) -> None:
        self._add("relays", name, relay)

    def route_refused(self, route: str, exc: BaseException) -> None:
        with self._lock:
            self._refused.append({"route": route, "reason": str(exc)})
        self.publish()

    def snapshot(self) -> dict:
        with self._lock:
            parts = {k: dict(v) for k, v in self._parts.items()}
            refused = list(self._refused)
        out = {k: {n: o.counters() for n, o in v.items()} for k, v in parts.items()}
        out["subscriptions"] = {n: {**s.counters(), "stalled": s.stalled,
                                    "last_age_ms": s.last_age_ms}
                                for n, s in parts["subscriptions"].items()}
        out["refused"] = refused
        return out

    def publish(self) -> None:
        self.bus.ensure_namespace(self.namespace, engine_config="json", scope=Scope.GLOBAL)
        self.bus.publish_state(self.namespace, self.snapshot())

    def start(self, period_s: float = REFRESH_S) -> "MediaHealth":
        """Publish now, then every ``period_s``."""
        self._stop.clear()
        self.publish()
        start_tick_thread("media-health", period_s, self.publish, stop=self._stop)
        return self

    def stop(self) -> None:
        self._stop.set()


__all__ = [
    "DemandPublisher", "DemandPublisherOptions", "DemandTracker", "DescriptionPublisher",
    "DescriptionPublisherOptions", "DescriptionReader", "Envelope", "MediaDescriptor",
    "MediaDescriptorError", "MediaHealth", "MediaVariant", "VariantChoice", "VariantTransport",
    "choose_variant", "demand_namespace", "parse_demand", "publish_description",
]
