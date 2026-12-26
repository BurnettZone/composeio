"""The media relay: an MJPEG-over-HTTP feed republished as a bus-lane variant (spec 108,
CMP-MEDIA-RELAY-APP, REQ-MEDIA-RELAY).

It reads a multipart MJPEG stream (a configured URL, or the http-mjpeg variant of a stream
description) and republishes each JPEG UNCHANGED, byte for byte, as a frame of one bus-lane jpeg
variant under a stream description of its own. It never re-encodes and never resizes. It is an
ordinary peer: it uses the bus's public publish and subscribe and a media lane, and the camera
service it reads from is not changed.

* It publishes its media health (its lane, its demand tracker and its own ``counters()``) under a
  name of its own, ``<app>/health/media/<lane>/<variant>``, from ``start()`` to ``stop()``, as a
  library or from the CLI. Its lane and variant name its frame topic, which two relays on one
  broker cannot share without mixing their frames, so two relays in one app, or two CLI relays,
  never replace each other's record.
* It checks ``require_media_link`` on its lane at start and does not start on a refusal. The
  refusal is logged and written to ``<app>/health/media/<lane>/<variant>/refused``, a name no
  running relay writes, so a refused relay never replaces a running relay's record.
* It pulls the source ONLY while it holds a live demand for its variant; with no demand it holds
  no source connection open, sends nothing and makes no attempt.
* ``live`` is false until the lane's ``published_count`` has grown since the current source
  started, and true from then on until the source stops. Its description says false at start,
  before any pull, so a viewer never reads a stream as live that has not yet sent a frame. A
  frame the lane fails to send, or still holds, leaves ``live`` as it was; a held frame counts
  when the lane sends it, which the relay checks every ``poll_s``. When a pull of the source
  ends, and at the relay's ``stop()``, the relay withdraws the frame the lane holds for it
  (``discard_held``), so no frame of an earlier source is sent later.
* DEMAND IS INTENT, independent of ``live``, so a viewer's demand never waits for ``live`` and
  the two cannot deadlock. When the source stops (end of stream, an error, or no bytes for
  ``source_timeout_s``) it publishes ``live`` false at once and holds no frame; it tries the
  source again every ``retry_s`` while a live demand exists, and sets ``live`` true again once a
  frame it offered since has been sent. A viewer that wants the stream keeps its demand record while it
  shows the stream as stopped.
* A JPEG the lane refuses for its size (over the lane's cap, or the broker's Maximum Packet
  Size) is not the source stopping: the relay skips that frame, counts it ``over_lane_cap``, and
  keeps its source connection and its ``live`` value.

THE LANE IS THE APP'S. ``stop()`` stops the relay only: the app that built the lane stops it
(``main`` does), and two relays may share one lane (different variants).

Build it as ``MediaRelay(bus, lane_transport, target, source, *, options=None)``: ``target`` is a
``MediaRelayTarget`` (the stream namespace, lane and variant it publishes), ``source`` the
http-mjpeg ``MediaVariant`` it reads (its URL, size, rate and frame bound), and ``options`` a
``MediaRelayOptions``. ``MediaRelay.from_description`` takes the source from a stream description.

Run it: ``python relay.py --url http://cam.local:8080/stream.mjpg --namespace
plugins/camera/feed/porch/relay --bus mqtt://<broker>:1883 --media-bytes-per-s 1000000``.
"""
from __future__ import annotations

import argparse
import dataclasses
import http.client
import logging
import threading
import time
from typing import Optional
from urllib.parse import urlsplit

from composebus.media import (MediaFrameTooLarge, MediaRouteRefused, check_id,
                              require_media_link)
from composeio.media import (DemandTracker, DescriptionPublisher, MediaDescriptor, MediaHealth,
                             MediaVariant, SCHEMA, VariantTransport)
from composebus.tick import guarded_tick, park

logger = logging.getLogger("composeio.media_relay")

#: A frame part may not be larger than this, whatever the variant says (the parser's bound).
MAX_PART_BYTES = 16 * 1024 * 1024


class SourceEnded(Exception):
    """The MJPEG source closed, failed, or went silent."""


class MjpegReader:
    """The JPEG parts of one multipart MJPEG response, in order."""

    def __init__(self, url: str, timeout_s: float):
        parts = urlsplit(url)
        conn_cls = (http.client.HTTPSConnection if parts.scheme == "https"
                    else http.client.HTTPConnection)
        self.conn = conn_cls(parts.hostname, parts.port, timeout=timeout_s)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        self.conn.request("GET", path)
        self.resp = self.conn.getresponse()
        if self.resp.status != 200:
            raise SourceEnded(f"source answered HTTP {self.resp.status}")
        ctype = self.resp.getheader("Content-Type", "")
        boundary = None
        for item in ctype.split(";"):
            k, _, v = item.strip().partition("=")
            if k.lower() == "boundary":
                boundary = v.strip().strip('"')
        if not ctype.lower().startswith("multipart/") or not boundary:
            raise SourceEnded(f"source is not multipart MJPEG ({ctype!r})")
        self.boundary = b"--" + boundary.encode("latin-1").lstrip(b"-")

    def _line(self) -> bytes:
        line = self.resp.readline(65537)
        if not line:
            raise SourceEnded("source closed the stream")
        return line.rstrip(b"\r\n")

    def next_jpeg(self) -> bytes:
        """The next part's bytes: skip to a boundary, read the part's headers, then read
        ``Content-Length`` bytes, or to the next boundary when the part gives no length."""
        self._skip_to_boundary()
        length = self._part_length()
        if length is not None:
            return self._read_length(length)
        return self._read_to_boundary()

    def _skip_to_boundary(self) -> None:
        line = self._line()
        while line.lstrip(b"-") != self.boundary.lstrip(b"-"):
            line = self._line()

    def _part_length(self) -> Optional[int]:
        """The part's headers, up to the blank line; its ``Content-Length``, or None."""
        length = None
        while True:
            line = self._line()
            if not line:
                return length
            k, _, v = line.partition(b":")
            if k.strip().lower() == b"content-length":
                length = int(v.strip())

    def _read_length(self, length: int) -> bytes:
        if not 0 < length <= MAX_PART_BYTES:
            raise SourceEnded(f"part of {length} bytes")
        data = self.resp.read(length)
        if len(data) != length:
            raise SourceEnded("source closed inside a part")
        return data

    def _read_to_boundary(self) -> bytes:
        buf = bytearray()                                 # no length: read to the boundary
        while True:
            line = self.resp.readline(65537)
            if not line:
                raise SourceEnded("source closed inside a part")
            if line.rstrip(b"\r\n").lstrip(b"-") == self.boundary.lstrip(b"-"):
                return bytes(buf).rstrip(b"\r\n")
            buf += line
            if len(buf) > MAX_PART_BYTES:
                raise SourceEnded("part over the parser's bound")

    def close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass


@dataclasses.dataclass(frozen=True)
class MediaRelayTarget:
    """What the relay publishes, all three required: ``stream_namespace`` (its stream
    description and the name its demand records are read under), and the ``lane`` and
    ``variant_id`` that name its frame topic ``_media/<lane>/<variant>`` (each matches
    ``[a-z][a-z0-9_]{0,31}``; anything else is a ValueError here)."""
    stream_namespace: str
    lane: str
    variant_id: str

    def __post_init__(self):
        check_id("lane", self.lane)
        check_id("variant", self.variant_id)


@dataclasses.dataclass(frozen=True)
class MediaRelayOptions:
    """The relay's optional settings: ``app_name`` (its health records' app, default the bus's
    ``bus_id``, else "media-relay"), ``source_timeout_s`` (no bytes for this long ends a pull,
    2 s), ``retry_s`` (the wait before the next try while a demand lasts, 1 s) and ``poll_s``
    (how often the relay checks for a demand, 0.05 s)."""
    app_name: Optional[str] = None
    source_timeout_s: float = 2.0
    retry_s: float = 1.0
    poll_s: float = 0.05


def mjpeg_source(url: str, width: int, height: int, max_fps: float,
                 max_frame_bytes: int) -> MediaVariant:
    """An http-mjpeg ``MediaVariant`` for a source known only by its URL (the CLI's case); its
    ``id`` is "source", a name the relay never publishes."""
    return MediaVariant("source", "jpeg", width, height, max_fps, max_frame_bytes,
                        VariantTransport("http-mjpeg", url=url))


class MediaRelay:
    """See the module docstring. ``lane_transport`` is a media lane (``MQTTMediaLane`` on the
    home bus); ``bus`` carries the relay's description and reads its demand records. Its
    variant has the ``source``'s width, height, max_fps and max_frame_bytes."""

    def __init__(self, bus, lane_transport, target: MediaRelayTarget, source: MediaVariant, *,
                 options: Optional[MediaRelayOptions] = None):
        if source.transport.kind != "http-mjpeg":
            raise ValueError(f"the relay reads an http-mjpeg variant, not "
                             f"{source.transport.kind!r} (variant {source.id!r})")
        options = options or MediaRelayOptions()
        lane, variant_id = target.lane, target.variant_id
        self.bus, self.lane_transport = bus, lane_transport
        self.target, self.source, self.options = target, source, options
        self.namespace = target.stream_namespace
        self.source_url = source.transport.url
        self.lane, self.variant_id = lane, variant_id
        self.descriptor = MediaDescriptor.parse({
            "schema": SCHEMA, "live": False, "updated_at": time.time(),
            "variants": [{"id": variant_id, "codec": "jpeg", "width": source.width,
                          "height": source.height, "max_fps": source.max_fps,
                          "max_frame_bytes": source.max_frame_bytes,
                          "transport": {"kind": "bus", "lane": lane}}]})
        self.app_name = options.app_name or getattr(bus, "bus_id", None) or "media-relay"
        self.health = MediaHealth(bus, self.app_name, name=f"{lane}/{variant_id}")
        self.health.add_lane(lane, lane_transport)
        self.health.add_relay(self.namespace, self)
        self.source_timeout_s = options.source_timeout_s
        self.retry_s, self.poll_s = options.retry_s, options.poll_s
        self.counts = {"frames": 0, "oversize_skipped": 0, "over_lane_cap": 0, "not_jpeg": 0,
                       "source_failures": 0, "source_connections": 0}
        self.started = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._watcher: Optional[threading.Thread] = None
        self._sent_before_us = lane_transport.published_count(lane, variant_id)
        # The lane's published_count when the current source started; None: nothing awaited.
        self._live_from: Optional[int] = None
        self._live_lock = threading.RLock()
        self._publisher: Optional[DescriptionPublisher] = None
        self._tracker: Optional[DemandTracker] = None

    @classmethod
    def from_description(cls, bus, lane_transport, descriptor, target: MediaRelayTarget, *,
                         options: Optional[MediaRelayOptions] = None) -> "MediaRelay":
        """A relay of a description's first http-mjpeg variant, at its size and rate."""
        d = MediaDescriptor.parse(descriptor)
        src = next((v for v in d.variants if v.transport.kind == "http-mjpeg"), None)
        if src is None:
            raise ValueError("the description has no http-mjpeg variant to relay")
        return cls(bus, lane_transport, target, src, options=options)

    # -- lifecycle ---------------------------------------------------------- #
    def start(self) -> "MediaRelay":
        try:
            require_media_link(getattr(self.lane_transport, "link", None),
                               name=f"the relay's lane {self.lane!r}",
                               beyond_home=getattr(self.lane_transport, "beyond_home", False))
        except MediaRouteRefused as exc:
            logger.error("media relay NOT started: %s", exc)
            refused = MediaHealth(self.bus, self.app_name,
                                  name=f"{self.lane}/{self.variant_id}/refused")
            refused.route_refused(f"relay {self.namespace}", exc)
            raise
        if not self.lane_transport.started:
            self.lane_transport.start()
        self._tracker = DemandTracker(self.bus, self.namespace, self.descriptor)
        self.health.add_tracker(self.namespace, self._tracker)
        self._publisher = DescriptionPublisher(self.bus, self.namespace, self.descriptor)
        self._publisher.start()
        self.health.start()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="media-relay", daemon=True)
        self._thread.start()
        self._watcher = threading.Thread(target=self._watch, name="media-relay-live", daemon=True)
        self._watcher.start()
        self.started = True
        return self

    def counters(self) -> dict:
        """``frames`` (offered to the lane), ``published`` (of those, handed to the network),
        ``oversize_skipped`` (over the variant's ``max_frame_bytes``),
        ``over_lane_cap`` (refused by the lane for its size), ``not_jpeg``, ``source_failures``
        and ``source_connections``."""
        sent = self.lane_transport.published_count(self.lane, self.variant_id)
        return {**self.counts, "published": sent - self._sent_before_us}

    def stop(self) -> None:
        self._stop.set()
        self.health.stop()
        if self._thread is not None:
            self._thread.join(self.source_timeout_s + 5)
        if self._watcher is not None:
            self._watcher.join(5)
        self._source_ended()                       # a shared lane runs on: withdraw our frame
        if self._publisher is not None:
            self._publisher.stop()
        if self._tracker is not None:
            self._tracker.close()
        self.started = False

    def _set_live(self, live: bool) -> None:
        if self._publisher is not None and self._publisher.descriptor.live != live:
            self._publisher.set_live(live)
            logger.info("media relay %s: live %s", self.namespace, live)

    def _source_started(self) -> None:
        with self._live_lock:
            self._live_from = self.lane_transport.published_count(self.lane, self.variant_id)

    def _live_if_sent(self) -> None:
        """``live`` true once the lane has sent a frame since the source started."""
        with self._live_lock:
            if self._live_from is None:
                return
            if self.lane_transport.published_count(self.lane, self.variant_id) > self._live_from:
                self._live_from = None
                self._set_live(True)

    def _source_ended(self) -> None:
        """The pull of the source is over: withdraw the frame the lane still holds, count one
        already sent, and await nothing more."""
        with self._live_lock:
            self.lane_transport.discard_held(self.lane, self.variant_id)
            self._live_if_sent()
            self._live_from = None

    def _source_stopped(self) -> None:
        """The source itself stopped: ``live`` false."""
        with self._live_lock:
            self._source_ended()
            self._set_live(False)

    # -- the work ----------------------------------------------------------- #
    def _watch(self) -> None:
        """Sees a held frame go out while the session is blocked reading the source."""
        tick = guarded_tick(self._live_if_sent, name="media-relay-live", bus=self.bus)
        while not self._stop.wait(self.poll_s):
            tick()

    def _run(self) -> None:
        tick = guarded_tick(self._session, name="media-relay", bus=self.bus)
        while not self._stop.wait(self.poll_s):
            tick()

    def _session(self) -> None:
        """One pull of the source, while the demand lasts; returns when it ends."""
        if not self._tracker.wanted(self.variant_id):
            return
        reader = None
        try:
            reader = MjpegReader(self.source_url, self.source_timeout_s)
            self.counts["source_connections"] += 1
            self._source_started()
            while not self._stop.is_set() and self._tracker.gate(self.variant_id):
                jpeg = reader.next_jpeg()
                if not jpeg.startswith(b"\xff\xd8"):
                    self.counts["not_jpeg"] += 1
                    continue
                if len(jpeg) > self.descriptor.variants[0].max_frame_bytes:
                    self.counts["oversize_skipped"] += 1
                    continue
                self._publish(jpeg)
        except (SourceEnded, OSError, http.client.HTTPException, ValueError) as exc:
            self.counts["source_failures"] += 1
            logger.warning("media relay %s: source stopped (%s)", self.namespace, exc)
            self._source_stopped()
            self._stop.wait(self.retry_s)
        finally:
            if reader is not None:
                reader.close()
            self._source_ended()                   # also when the demand lapsed

    def _publish(self, jpeg: bytes) -> None:
        """Publish one frame. One the lane refuses for its size is skipped and counted
        ``over_lane_cap``; any other error is the caller's."""
        try:
            self.lane_transport.publish_media(self.lane, self.variant_id, jpeg,
                                              capture_ms=int(time.time() * 1000))
        except MediaFrameTooLarge as exc:
            self.counts["over_lane_cap"] += 1
            if self.counts["over_lane_cap"] == 1:       # once: a camera repeats it every frame
                logger.warning("media relay %s: frame skipped, later ones are only counted (%s)",
                               self.namespace, exc)
            return
        self.counts["frames"] += 1
        self._live_if_sent()                            # after the send: never live before one


def main(argv=None) -> int:          # pragma: no cover - a hand-run entry point
    from composeio.media_lane_mqtt import MQTTMediaLane, MQTTMediaLaneOptions
    from composeio.source_bus import acquire_bus
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--url", required=True, help="the MJPEG source")
    p.add_argument("--namespace", required=True, help="the relay's stream namespace")
    p.add_argument("--bus", required=True,
                   help="the bus, mqtt://host:port (the control connection; the lane opens its "
                        "own connection to the same broker)")
    p.add_argument("--lane", default="relay")
    p.add_argument("--variant", default="relay")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    p.add_argument("--fps", type=float, default=15)
    p.add_argument("--max-frame-bytes", type=int, default=262144)
    p.add_argument("--media-bytes-per-s", type=float, required=True,
                   help="the lane's media budget, bytes a second (required: no default)")
    p.add_argument("--beyond-home", action="store_true",
                   help="the lane's link reaches beyond the home network (the relay refuses)")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    bus = acquire_bus(a.bus, label="media-relay")
    control = next(iter(bus.connectors("global")), None)
    if control is None:
        p.error(f"no control connection for --bus {a.bus!r}")
    # The lane's client ids grow from the control connection's own id, so two CLI relays on one
    # broker never share a client id.
    lane = MQTTMediaLane.for_transport(
        control, media_bytes_per_s=a.media_bytes_per_s,
        options=MQTTMediaLaneOptions(clock=bus.bus_time, beyond_home=a.beyond_home))
    relay = MediaRelay(bus, lane, MediaRelayTarget(a.namespace, a.lane, a.variant),
                       mjpeg_source(a.url, a.width, a.height, a.fps, a.max_frame_bytes))
    relay.start()
    try:
        park(None, name="media-relay", bus=bus)           # until Ctrl-C
    finally:
        relay.stop()
        lane.stop()                                       # the app built the lane
    return 0


if __name__ == "__main__":           # pragma: no cover
    raise SystemExit(main())
