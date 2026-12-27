"""
media_view: a live picture from a camera feed (Python render tier).

The widget shows the newest JPEG of an HTTP multipart feed (``multipart/x-mixed-replace``, one
``Content-Length`` for each part).  Its input is a stream description, a JSON object with
``"schema": "composeio.media/1"`` that is read from a bus value; the scene holds no address.  A thread
reads the feed and keeps only the newest picture.  ``draw`` decodes that picture, scales it (nearest
neighbour) to the widget's rectangle and hands the rows to ``Canvas.blit_rows`` as ``PixelRows``.

This module is the library half only.  The widget is not registered with the scene parser or with the
palette of the composer, so a scene cannot name it yet; Python code builds it with
``MediaViewWidget(widget_id, descriptor, options)``.

What the widget accepts from the bus, and what it does with it:

* The description is read by ``composeio.media.MediaDescriptor.parse`` (the media lane's own parser), so
  every rule of that parser holds here: a description it refuses is "bad" and the widget keeps what it had;
  only a ``schema`` other than ``composeio.media/1`` is "unsupported", and only once the text is read whole.  The variant is chosen by
  ``composeio.media.choose_variant``, after the variants whose address this widget forbids are dropped.
* Address: ``http://`` only, with a numeric IPv4 address (four decimal parts, no leading zeros) or a
  ``.local`` name.  A variant with any other scheme, name or form (one number, hex, octal, short forms, IPv6)
  is not played; when no variant is left the description is "unsupported".  A description comes from the bus, so no value of it may lead a
  display out of the home network: the address, or every address the name resolves to, must lie in
  127/8, 10/8, 172.16/12, 192.168/16 or 169.254/16.  0.0.0.0, 255.255.255.255, multicast and public
  addresses are refused.  Each attempt resolves a name once, checks the answer, and connects to that
  very address (a second resolution never happens, so a name that answers differently the second time
  cannot redirect the connection); the ``Host`` header carries the name, and the connected peer is checked
  again.  A name that resolves to several addresses is refused when any one is outside the ranges: an
  answer that mixes a public address into a ``.local`` name is not one this widget trusts a part of.
  Answers in IPv6 are ignored.  The resolution has a time limit (``RESOLVE_SECONDS``) and runs in a thread
  of its own, which ``stop`` does not wait for; that thread cannot be interrupted and ends when the system
  call returns (at most one is out at a time for a feed).  Proxy settings of the environment are not
  used (``http.client`` does not read them).  Redirects are not followed (a 3xx answer counts as a failed
  attempt), so the host a description names is the only host asked.
* Of the variants this tier can play (jpeg over http-mjpeg, at most 1024 by 1024 pixels and 240 frames a
  second, a frame limit the library allows, an address above), the one with the largest area wins, then the
  highest ``max_fps``, then the earliest in the list.  A new description that
  differs in any key of the chosen variant (also only in the frame limit) ends the running feed, forgets its
  picture and starts a new feed; an equal one changes nothing.
* Reading is bounded: a header line, the number of header lines, a part's size (at most
  ``MAX_PICTURE`` bytes and at most the variant's ``max_frame_bytes``) and every wait are all limited.
  A feed that breaks one of these is hung up on and asked again after a pause.  The waits, and what ends
  each: the connect takes at most ``CONNECT_SECONDS`` (3 s); a name resolves within ``RESOLVE_SECONDS``
  (3 s); the status line and the headers of the answer, from sending the request to the blank line, take at
  most ``PART_SECONDS`` (10 s) IN TOTAL, however slowly the bytes come (a timer hangs up the connection);
  the time before a part's delimiter is at most ``READ_SECONDS`` (10 s) in total; each part, from its
  delimiter to its last byte, takes at most ``PART_SECONDS`` (10 s) in total; no single read waits longer
  than ``READ_SECONDS``; the head timer's own end waits for its thread at most 1 s (in practice it is
  instant); the pause between two tries is at most ``BACKOFF_MAX`` (5 s).  An answer that says
  ``Transfer-Encoding: chunked`` (in any letter case, alone or in a list of codings) is refused as soon as
  its head is read: ``http.client`` would read the chunk framing itself, inside one read, outside these
  limits.  ``stop`` returns at once and ends the waits above at once, with two exceptions.  A connect that stalls
  runs to its own limit (``CONNECT_SECONDS``, 3 s) before the feed's thread ends.  A name that is still
  resolving does not hold the feed's thread: that thread ends at once, and the resolver's own thread (the
  system call cannot be interrupted) ends when the call returns.
* The description's ``live`` must be true or false (a missing or other value makes the whole description
  'bad', and the widget keeps what it had).  With ``live`` false
  the producer says the stream is not running: no connection is made, and the lane is 'no_signal' (black).
  When it turns true the widget connects; when it turns false the running feed ends and its picture is
  forgotten.
* A picture is shown only if it starts like a JPEG and its frame header gives a size from
  ``1`` to ``MAX_DIM`` pixels a side.  Anything else is dropped before it can look like a signal.
* The decoder is the one that the render tier already needs: Skia.  A missing decoder or a picture that
  does not decode leaves the rectangle black and is counted in ``decode_errors``.
* "Live" means: a valid picture arrived less than ``no_signal_after_ms`` ago by the monotonic clock
  (the wall clock, and the producer's capture time, are never used, so a clock step cannot make an old
  picture look new or a new one look old).  A widget that is not live draws black, never the old picture.
* Two widgets on one feed open two connections, for now: nothing is shared between them.  A camera that
  serves one client at a time would need a shared reader.
* Paint: the widget saves the canvas state, sets its own paint (a black ground, no shadow), and restores.
  A canvas whose ``save`` and ``restore`` cover the paint (the drawing contract) gets the caller's fill
  colour, shadow and gradient back.  The Skia canvas's do not cover them, so after ``draw`` its fill colour
  is black, its shadow is cleared and its gradient is gone: that is the widget's own black ground, and a
  widget cannot read a canvas's paint back to mend it.  The picture leaves nothing of its own on any
  canvas: the Skia canvas's ``blit_rows`` keeps the paint it finds (here the black ground's) and puts it
  back.  A caller sets its paint before each draw, as every widget does.
* The positions and sizes handed to ``blit_rows`` are plain ints (a numpy integer is not one for the size
  check of a ``PixelRows``), whatever numbers the rectangle was made of.
* ``draw`` never raises for the rectangle: NaN, infinity or a size past ``MAX_RECT`` give the black ground
  only, and a picture is handed to ``blit_rows`` only at positions it takes (-32767 .. 32767, at most
  32767 wide and high), cut to what that call can address.
* The row window of the canvas is not used to cut the picture: a window is in scene rows, and the widget
  may be drawn under a transform.  A canvas drops what is outside its pass.
"""

from __future__ import annotations

import dataclasses
import http.client
import math
import re
import socket
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from ...media import (Envelope, MediaDescriptor, MediaDescriptorError, MediaVariant,
                      choose_variant as shared_choose_variant)
from ..canvas import PIXEL_RGB565BE, Canvas, PixelRows, Size
from ..widget import Constraints, Rect, Widget

MAX_DIM = 1024                      # the largest picture side this tier plays
MAX_FPS = 240                       # the library's own limit on a variant's rate
MAX_FRAME_BYTES = 16777216          # the library's own limit on a variant's frame size
MAX_PICTURE = 262144                # bytes of one JPEG, at most
MAX_LINE = 1024                     # bytes of one header line
MAX_HEADERS = 16                    # header lines of one part
MAX_BLANK = 8                       # blank lines between two parts
MAX_OUTPUT_PIXELS = 1 << 24         # a picture is not scaled to more pixels than this
CONNECT_SECONDS = 3.0
RESOLVE_SECONDS = 3.0               # the most a name may take to resolve
MAX_RECT = 1 << 30                  # a rectangle with a side larger than this is not given a picture
MAX_POS = 32767                     # Canvas.blit_rows takes x and y within -MAX_POS .. MAX_POS
READ_SECONDS = 10.0                 # no byte at all for this long: the feed is stuck
PART_SECONDS = 10.0                 # one part, header to last byte, must be done by then
BACKOFF_FIRST, BACKOFF_MAX = 0.25, 5.0
DEFAULT_NO_SIGNAL_MS = 2000
FITS = ("contain", "cover")

_OCTET = r"(?:0|[1-9][0-9]{0,2})"
_NUMERIC = re.compile(rf"{_OCTET}(?:\.{_OCTET}){{3}}", re.ASCII)
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_LOCAL = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.local", re.ASCII)
_URL = re.compile(r"http://([^/:?#@\s\\]+)(?::([0-9]{1,5}))?(/(?:(?![#@\\])[!-~])*)", re.ASCII)
_BOUNDARY = re.compile(r'boundary="?([^";\s]+)"?', re.ASCII | re.IGNORECASE)


# -- what a description may name -------------------------------------------------------------------------

def parse_http_url(url: Any) -> Optional[Tuple[str, int, str]]:
    """(host, port, path) of ``http://host[:port]/path`` whose host is a numeric IPv4 address or a
    ``.local`` name; otherwise None.  No other scheme, no user name, no fragment."""
    if not isinstance(url, str):
        return None
    m = _URL.fullmatch(url)
    if not m:
        return None
    host, port, path = m.group(1), int(m.group(2) or 80), m.group(3)
    if not 1 <= port <= 65535:
        return None
    if _NUMERIC.fullmatch(host):
        if any(int(part) > 255 for part in host.split(".")):
            return None
    elif not _LOCAL.fullmatch(host):
        return None
    return host, port, path


def address_allowed(text: Any) -> bool:
    """True for a numeric IPv4 address in loopback 127/8, 10/8, 172.16/12, 192.168/16 or link-local
    169.254/16, written as four decimal parts with no leading zeros.  Everything else is False: public
    addresses, 0.0.0.0, 255.255.255.255, multicast, other written forms, anything that is not a str."""
    if not isinstance(text, str) or not _NUMERIC.fullmatch(text):
        return False
    a, b, c, d = (int(part) for part in text.split("."))
    if max(a, b, c, d) > 255:
        return False
    return a in (10, 127) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168) or (a == 169 and b == 254)


def pick_address(answers: Any) -> Optional[str]:
    """The address to connect to out of the answers to one resolution: the first one, but only if every
    answer is allowed.  One answer outside the ranges refuses them all (an empty list too)."""
    found = list(answers)
    if not found or not all(address_allowed(a) for a in found):
        return None
    return found[0]


def resolve_ipv4(host: str, port: int) -> List[str]:
    """The IPv4 addresses a name resolves to, in the order they came.  IPv6 answers are left out."""
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    return [info[4][0] for info in infos if info[0] == socket.AF_INET]


# JSON white space is these four characters and no others.  Written so that no part of it can be matched in
# two ways, so a long run of spaces is read once.
_GONE_TEXT = re.compile(r"[ \t\n\r]*(?:(?:null|\{[ \t\n\r]*\})[ \t\n\r]*)?")


def _is_gone(description: Any) -> bool:
    """None, an empty object, and a text that is empty, ``null`` or an empty object ``{}`` as JSON: JSON white
    space may stand before and after it and inside the braces (bytes are read as UTF-8).  All say the same
    thing: there is no description now.  Text that only looks like one of them (``{}x``, ``[ ]``) is not."""
    if description is None:
        return True
    if isinstance(description, (bytes, bytearray)):
        description = bytes(description).decode("utf-8", "replace")
    if isinstance(description, str):
        return _GONE_TEXT.fullmatch(description) is not None
    return isinstance(description, dict) and not description


def _address_allowed_here(variant: MediaVariant) -> bool:
    """This widget's own rule about where it may connect.  An http-mjpeg variant must name ``http://`` and a
    numeric address in a private range, or a ``.local`` name (checked again at each connect).  A variant of
    another kind is not judged here: the library's envelope refuses it."""
    transport = variant.transport
    if transport.kind != "http-mjpeg":
        return True
    parsed = parse_http_url(transport.url)
    return parsed is not None and (not _NUMERIC.fullmatch(parsed[0]) or address_allowed(parsed[0]))


def _feed_variant(variant: MediaVariant) -> Dict[str, Any]:
    """The variant as the widget keeps it: what the feed is built from, and what decides 'same'."""
    host, port, path = parse_http_url(variant.transport.url) or ("", 0, "")
    return {"id": variant.id, "width": variant.width, "height": variant.height, "host": host,
            "port": port, "path": path, "max_frame_bytes": variant.max_frame_bytes}


def choose_variant(description: Any, max_frame_bytes: int = 0) -> Tuple[str, Optional[Dict[str, Any]]]:
    """('ok', variant) | ('stopped', variant) | ('unsupported', None) | ('gone', None) | ('bad', None).

    The description is read by ``composeio.media.MediaDescriptor.parse`` and the variant is chosen by
    ``composeio.media.choose_variant``; this function adds only what is the widget's own.

    * 'gone': None, an empty text, ``null``, ``{}`` (JSON white space allowed round it and inside the braces)
      or an empty object; this is looked at first.
    * 'unsupported': a ``schema`` other than ``composeio.media/1``; or no variant is left that this tier can
      play.  The variants it can play are jpeg over http-mjpeg, 1024 by 1024 pixels at most, 240 frames a
      second at most, a frame limit within ``max_frame_bytes`` (the library's largest, 16777216, when that is
      0), and an address this widget accepts: variants whose address it forbids are dropped BEFORE the
      choice, so a public address can never win over a private one.
    * 'bad': any other refusal by the library (a later version that is too big, not JSON or has a duplicate key too).
    * 'ok', or 'stopped' when ``live`` is false (the producer says the stream is not running).

    Of the variants that fit, the largest area wins, then the highest ``max_fps``, then the earliest."""
    if _is_gone(description):
        return "gone", None
    try:
        parsed = MediaDescriptor.parse(description)
    except MediaDescriptorError as exc:
        return ("unsupported" if exc.rule == "schema" else "bad"), None
    kept = tuple(v for v in parsed.variants if _address_allowed_here(v))
    envelope = Envelope({"jpeg"}, MAX_DIM, MAX_DIM, MAX_FPS, max_frame_bytes or MAX_FRAME_BYTES,
                        {"http-mjpeg"})
    chosen = shared_choose_variant(dataclasses.replace(parsed, variants=kept), envelope).variant
    if chosen is None:
        return "unsupported", None
    return ("ok" if parsed.live else "stopped"), _feed_variant(chosen)


# -- the picture ------------------------------------------------------------------------------------------

_NO_LENGTH = frozenset([0x01] + list(range(0xD0, 0xDA)))     # markers with no length field
_NOT_FRAME = frozenset([0xC4, 0xC8, 0xCC])                    # in the SOF range, but not frame headers


def jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    """(width, height) from the frame header of a JPEG, read without decoding; None if the data does not
    start like a JPEG or has no frame header before its scan data."""
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    i = 2
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1                                   # fill byte
        elif marker in _NO_LENGTH:
            i += 2
        elif 0xC0 <= marker <= 0xCF and marker not in _NOT_FRAME:
            return _frame_size(data, i)
        else:
            seglen = data[i + 2] * 256 + data[i + 3]
            if marker == 0xDA or seglen < 2:
                return None
            i += 2 + seglen
    return None


def _frame_size(data: bytes, i: int) -> Optional[Tuple[int, int]]:
    if data[i + 2] * 256 + data[i + 3] < 8 or i + 9 > len(data):
        return None
    return data[i + 7] * 256 + data[i + 8], data[i + 5] * 256 + data[i + 6]


def acceptable_picture(data: bytes) -> bool:
    """A JPEG whose size is 1 .. MAX_DIM a side."""
    size = jpeg_size(data)
    return size is not None and 1 <= size[0] <= MAX_DIM and 1 <= size[1] <= MAX_DIM


def decode_rgb565(jpeg: bytes) -> Any:
    """The picture as an (h, w) uint16 array of RGB565 values.  ImportError: no decoder here.
    ValueError: the data does not decode."""
    import numpy as np
    import skia                                       # the render tier's own decoder; nothing is added
    image = skia.Image.MakeFromEncoded(skia.Data.MakeWithCopy(jpeg))
    if image is None or not 1 <= image.width() <= MAX_DIM or not 1 <= image.height() <= MAX_DIM:
        raise ValueError("not a picture this tier decodes")
    rgba = image.toarray(colorType=skia.ColorType.kRGBA_8888_ColorType, alphaType=skia.AlphaType.kOpaque_AlphaType)
    a = np.asarray(rgba[:, :, :3], dtype=np.uint16)
    return ((a[:, :, 0] >> 3) << 11) | ((a[:, :, 1] >> 2) << 5) | (a[:, :, 2] >> 3)


def fit_rect(rect: Tuple[int, int, int, int], pw: int, ph: int, fit: str) -> Optional[Tuple[int, int, int, int]]:
    """(x, y, w, h) of a pw x ph picture scaled into ``rect`` (x, y, w, h), centred: ``contain`` leaves
    bars, ``cover`` overflows the rectangle.  None if either is empty."""
    rx, ry, rw, rh = rect
    if min(rw, rh, pw, ph) < 1:
        return None
    sx, sy = rw / pw, rh / ph
    s = max(sx, sy) if fit == "cover" else min(sx, sy)
    dw, dh = max(1, int(pw * s + 0.5)), max(1, int(ph * s + 0.5))
    return rx + (rw - dw) // 2, ry + (rh - dh) // 2, dw, dh


def scale_rows(pixels: Any, placed: Tuple[int, int, int, int], view: Tuple[int, int, int, int]) -> bytes:
    """The part ``view`` (x, y, w, h, inside ``placed``) of the picture ``pixels`` scaled to ``placed``
    (nearest neighbour, pixel centres), as RGB565 with the high byte first."""
    import numpy as np
    dx0, dy0, dw, dh = placed
    vx, vy, vw, vh = view
    ph, pw = pixels.shape
    ys = ((2 * np.arange(vy - dy0, vy - dy0 + vh, dtype=np.int64) + 1) * ph) // (2 * dh)
    xs = ((2 * np.arange(vx - dx0, vx - dx0 + vw, dtype=np.int64) + 1) * pw) // (2 * dw)
    return pixels[ys][:, xs].astype(">u2").tobytes()


# -- the newest picture ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Held:
    jpeg: Optional[bytes]
    seq: int
    arrived: float
    undecodable: bool


class _Newest:
    """The one picture the widget holds: the newest that arrived.  No queue."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._held = _Held(None, 0, 0.0, False)

    def put(self, jpeg: bytes) -> None:
        with self._lock:
            self._held = _Held(jpeg, self._held.seq + 1, self._clock(), False)

    def mark_undecodable(self, seq: int) -> None:
        with self._lock:
            h = self._held
            if h.seq == seq:
                self._held = _Held(h.jpeg, h.seq, h.arrived, True)

    def view(self) -> _Held:
        with self._lock:
            return self._held


# -- the thread that reads the feed ----------------------------------------------------------------------

@dataclass(frozen=True)
class _Target:
    host: str
    port: int
    path: str
    limit: int          # the most bytes a picture may have


def _hang_up(sock: Optional[socket.socket]) -> None:
    """Shut the connection at once, which also wakes a thread that is blocked reading it."""
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _HeadDeadline:
    """A total time limit on the request and on the status line and headers of its answer.  The socket's own
    time limit starts over with every byte, so a sender who trickles the head could keep it open for ever; this
    timer hangs the connection up when ``seconds`` have passed since the ``with`` began.  Leaving the ``with``
    (the head came, or anything failed) stops the timer and waits for its thread, so none is left behind, and
    nothing can fire afterwards: the timer holds only this one socket and does nothing once it is over, so it
    can never hang up a later connection."""

    def __init__(self, sock: socket.socket, seconds: float) -> None:
        self._sock = sock
        self._lock = threading.Lock()
        self._over = False
        self.expired = False
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.name = "media_view-head"
        self._timer.daemon = True

    def _fire(self) -> None:
        with self._lock:
            if self._over:
                return
            self.expired = True
            _hang_up(self._sock)

    def __enter__(self) -> "_HeadDeadline":
        self._timer.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        with self._lock:
            self._over = True
        self._timer.cancel()
        self._timer.join(1.0)


def _boundary_of(resp: http.client.HTTPResponse) -> Optional[bytes]:
    ctype = resp.getheader("Content-Type", "") or ""
    if ctype.split(";", 1)[0].strip().lower() != "multipart/x-mixed-replace":
        return None
    m = _BOUNDARY.search(ctype)
    return m.group(1).encode("latin-1", "replace") if m else None


class _Cut(Exception):
    """The feed ended, or broke a limit: hang up."""


class _Reader:
    """Bytes of one response, one read at a time, each with the time that is left as its limit, so that a
    sender who trickles bytes can not keep a line or a part open for ever."""

    def __init__(self, resp: http.client.HTTPResponse, sock: socket.socket, halt: threading.Event) -> None:
        self._resp, self._sock, self._halt = resp, sock, halt
        self._buf = bytearray()

    def _fill(self, deadline: float) -> None:
        left = deadline - time.monotonic()
        if left <= 0 or self._halt.is_set():
            raise _Cut("time")
        self._sock.settimeout(left)
        try:
            chunk = self._resp.read1(8192)
        except TimeoutError:
            raise _Cut("time") from None
        if not chunk:
            raise _Cut("end")
        self._buf += chunk

    def line(self, deadline: float) -> bytes:
        """The next line, without its line end; at most MAX_LINE bytes of it."""
        while True:
            i = self._buf.find(b"\n", 0, MAX_LINE + 1)
            if i >= 0:
                line = bytes(self._buf[:i]).rstrip(b"\r")
                del self._buf[:i + 1]
                return line
            if len(self._buf) > MAX_LINE:
                raise _Cut("line")
            self._fill(deadline)

    def take(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            self._fill(deadline)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data


def _is_chunked(resp: http.client.HTTPResponse) -> bool:
    """True if the answer's Transfer-Encoding is or lists ``chunked``, in any letter case.  ``http.client``
    decodes chunks only for a header that is exactly ``chunked``; any other form it leaves undecoded, which
    would not be a feed either.  With a Content-Length as well, chunked wins (RFC 9112), so it is refused too.
    Several Transfer-Encoding lines are read as one list."""
    if resp.chunked:
        return True
    codings = (resp.getheader("Transfer-Encoding", "") or "").split(",")
    return any(c.split(";", 1)[0].strip().lower() == "chunked" for c in codings)


def _open_socket(ip: str, port: int, seconds: float) -> socket.socket:
    """A TCP connection to exactly this address (no name, so no resolution happens here)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(seconds)
        sock.connect((ip, port))
    except BaseException:
        sock.close()
        raise
    return sock


class _Lookup:
    """One resolution of a name, in a thread of its own, so that a resolver that does not come back (it
    cannot be interrupted) holds up neither the feed's wait nor ``stop``.  The thread holds the name, the
    resolver and this object only, and ends when the resolver returns."""

    def __init__(self, resolve: Callable[[str, int], List[str]], host: str, port: int) -> None:
        self.done = threading.Event()
        self.answers: List[str] = []
        self.failed = False
        threading.Thread(target=self._run, args=(resolve, host, port), daemon=True,
                         name="media_view-resolve").start()

    def _run(self, resolve: Callable[[str, int], List[str]], host: str, port: int) -> None:
        try:
            self.answers = list(resolve(host, port))
        except Exception:
            self.failed = True
        finally:
            self.done.set()


class _Feed(threading.Thread):
    """One feed: connects, reads parts, hands each valid picture to the slot; after an end or a failure
    it pauses (0.25 s, doubling up to 5 s; the pause starts over after a connection that gave a picture)
    and connects again.  It holds no reference to the widget, so a widget that is dropped can be
    collected, and ``stop`` ends the thread from any state."""

    def __init__(self, target: _Target, slot: _Newest,
                 resolve: Optional[Callable[[str, int], List[str]]] = None) -> None:
        super().__init__(daemon=True, name="media_view-feed")
        self._target, self._slot = target, slot
        self._resolve = resolve if resolve is not None else resolve_ipv4
        self._lookup: Optional[_Lookup] = None
        self._halt = threading.Event()
        self._guard = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self.connections = 0
        self.errors = 0
        self.rejected = 0                  # pictures dropped: not a JPEG, or a size not allowed
        self.last_error = ""
        self._pictures = 0                 # pictures the running connection has given, however it ends

    def stop(self) -> None:
        self._halt.set()
        with self._guard:
            sock, lookup = self._sock, self._lookup
        if lookup is not None:
            lookup.done.set()               # wakes a feed that waits for a name; the resolver thread runs on alone
        _hang_up(sock)

    def run(self) -> None:
        delay = BACKOFF_FIRST
        while not self._halt.is_set():
            self._pictures = 0
            try:
                self._session()
            except _Cut as cut:
                self.last_error = f"cut: {cut}"
            except Exception as exc:           # one bad connection never ends the thread
                self.errors += 1
                self.last_error = type(exc).__name__
            pause = BACKOFF_FIRST if self._pictures else delay
            delay = min(pause * 2, BACKOFF_MAX)
            if self._halt.wait(pause):
                return

    def _adopt(self, sock: Optional[socket.socket]) -> bool:
        with self._guard:
            self._sock = sock
        return not self._halt.is_set()

    def _address(self) -> str:
        """The one address this attempt connects to: the numeric host itself, or the first answer of ONE
        resolution of the ``.local`` name.  _Cut if it is refused, fails, or takes too long."""
        host = self._target.host
        if _NUMERIC.fullmatch(host):
            answers = [host]
        else:
            answers = self._resolved(host)
        ip = pick_address(answers)
        if ip is None:
            raise _Cut("address")
        return ip

    def _resolved(self, host: str) -> List[str]:
        with self._guard:
            if self._lookup is not None and not self._lookup.done.is_set():
                raise _Cut("resolver busy")          # an earlier resolution is still out: never pile them up
            if self._halt.is_set():
                raise _Cut("stop")
            lookup = self._lookup = _Lookup(self._resolve, host, self._target.port)
        lookup.done.wait(RESOLVE_SECONDS)
        if self._halt.is_set():
            raise _Cut("stop")
        if not lookup.done.is_set():
            raise _Cut("resolve time")
        if lookup.failed:
            raise _Cut("resolve failed")
        return lookup.answers

    def _session(self) -> None:
        """One connection.  Each picture it gives is counted in ``_pictures`` as it comes, so the count
        stands whatever ends the connection (a cut, a reset, a timeout, an error in the clean-up)."""
        t = self._target
        ip = self._address()
        sock = _open_socket(ip, t.port, CONNECT_SECONDS)
        conn = http.client.HTTPConnection(t.host, t.port, timeout=CONNECT_SECONDS)
        conn.sock = sock                     # the connection to the checked address; nothing resolves again
        try:
            peer = sock.getpeername()[0]
            if peer != ip or not address_allowed(peer):
                raise _Cut("peer")
            self.connections += 1
            if not self._adopt(sock):        # getresponse hands the socket to the response: keep our own handle
                return
            sock.settimeout(READ_SECONDS)
            resp = self._ask(conn, sock)
            boundary = _boundary_of(resp)
            if resp.status != 200 or boundary is None:      # a redirect is a refusal, never followed
                return
            if _is_chunked(resp):       # its framing would be read inside one read, with no total limit
                raise _Cut("chunked")
            self._read_parts(_Reader(resp, sock, self._halt), boundary)
        finally:
            self._adopt(None)
            _hang_up(sock)
            conn.close()
            sock.close()

    def _ask(self, conn: http.client.HTTPConnection, sock: socket.socket) -> http.client.HTTPResponse:
        """Send the request and read the status line and headers, within PART_SECONDS in total.  _Cut when
        that time runs out (the connection is hung up; the feed asks again after its pause)."""
        with _HeadDeadline(sock, PART_SECONDS) as deadline:
            try:
                conn.request("GET", self._target.path,
                             headers={"Accept": "multipart/x-mixed-replace", "Connection": "close"})
                resp = conn.getresponse()
            except Exception:
                if deadline.expired:
                    raise _Cut("head time") from None
                raise
            if deadline.expired:        # http.client takes the end of a hung-up head for its end: a head cut short
                raise _Cut("head time")
            return resp

    def _read_parts(self, reader: _Reader, boundary: bytes) -> None:
        try:
            while not self._halt.is_set():
                self._offer(self._one_part(reader, boundary))
        except _Cut as cut:
            self.last_error = f"cut: {cut}"

    def _offer(self, body: bytes) -> None:
        if acceptable_picture(body):
            self._slot.put(body)
            self._pictures += 1
        else:
            self.rejected += 1

    def _delimiter(self, reader: _Reader, boundary: bytes) -> float:
        """Skip blank lines up to the part delimiter; the time by which the part must be complete."""
        allowed = {b"--" + boundary}
        if boundary.startswith(b"--"):
            allowed.add(boundary)
        idle = time.monotonic() + READ_SECONDS
        for _ in range(MAX_BLANK + 1):
            line = reader.line(idle).strip()
            if line:
                if line not in allowed:
                    raise _Cut("delimiter")
                return time.monotonic() + PART_SECONDS
        raise _Cut("blank lines")

    def _one_part(self, reader: _Reader, boundary: bytes) -> bytes:
        """The body of the next part.  _Cut for anything that is not a part that stays inside the limits."""
        end = self._delimiter(reader, boundary)
        length = None
        for _ in range(MAX_HEADERS + 1):
            line = reader.line(end)
            if not line.strip():
                break
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip().lower() == "content-length":
                text = value.strip()
                length = int(text) if text.isascii() and text.isdigit() else -1
        else:
            raise _Cut("headers")
        if length is None or not 1 <= length <= self._target.limit:
            raise _Cut("length")
        return reader.take(length, end)


class _FeedBox:
    """Holds the running feed.  The widget's finalizer calls ``stop`` on this box (never on the widget)."""

    def __init__(self) -> None:
        self.feed: Optional[_Feed] = None

    def swap(self, new: Optional[_Feed]) -> Optional[_Feed]:
        old, self.feed = self.feed, new
        return old

    def stop(self) -> None:
        old = self.swap(None)
        if old is not None:
            old.stop()


# -- the widget --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class MediaViewOptions:
    """The optional settings of a MediaViewWidget.  ``fit``: ``contain`` (the whole picture, with black
    bars) or ``cover`` (fills the rectangle, cuts the overflow); anything else means ``contain``.
    ``no_signal_after_ms``: the age at which a picture stops being live.  ``width``, ``height``: the size
    the widget asks for.  ``clock``: seconds that never step back, for the age of a picture."""
    fit: str = "contain"
    no_signal_after_ms: int = DEFAULT_NO_SIGNAL_MS
    width: float = 360
    height: float = 360
    clock: Callable[[], float] = time.monotonic


def _number(value: Any, default: float, least: float) -> float:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok and value >= least else default


def _rect_ints(rect: Rect) -> Optional[Tuple[int, int, int, int]]:
    """The rectangle in whole numbers; None for NaN, infinity or a size past MAX_RECT (the arithmetic of
    the scaling stays far inside 64 bits), so no rectangle can make ``draw`` raise."""
    try:
        box = math.floor(rect.x), math.floor(rect.y), math.floor(rect.w), math.floor(rect.h)
    except (ValueError, OverflowError, TypeError):
        return None
    return box if max(abs(n) for n in box) <= MAX_RECT else None


class MediaViewWidget(Widget):
    """Live picture surface.  ``descriptor``: the stream description (a JSON text, bytes or an object),
    or None for none.  The feed thread starts when a description with a playable variant arrives and ends
    on ``stop``, on ``on_unmount``, when the description changes, or when the widget is dropped."""

    def __init__(self, widget_id: str, descriptor: Any, options: Optional[MediaViewOptions] = None) -> None:
        opts = options if options is not None else MediaViewOptions()
        self._opts = opts
        self._lock = threading.Lock()
        self._box = _FeedBox()
        self._finalizer = weakref.finalize(self, self._box.stop)
        self._slot = _Newest(opts.clock)
        self._variant: Optional[Dict[str, Any]] = None
        self._status = "gone"
        self._decoded: Tuple[int, Any] = (0, None)
        self._scaled: Tuple[Any, bytes] = (None, b"")
        self.fit = opts.fit if opts.fit in FITS else "contain"
        self.no_signal_after_ms = int(_number(opts.no_signal_after_ms, DEFAULT_NO_SIGNAL_MS, 1))
        self.decode_errors = 0
        self.decoder_missing = False
        super().__init__(widget_id, "media_view")
        self._width = _number(opts.width, 360, 0)
        self._height = _number(opts.height, 360, 0)
        if descriptor is not None:
            self.on_descriptor(descriptor)

    # -- bus input --------------------------------------------------------------------------------------
    def on_descriptor(self, value: Any) -> str:
        """Take a new description: 'ok' | 'stopped' | 'same' | 'unsupported' | 'gone' | 'bad'.  A bad value
        keeps what the widget had; any other change ends the old feed, forgets its picture and starts the new
        one.  'stopped' (``live`` false) starts no feed."""
        status, variant = choose_variant(value)
        if status == "bad":
            return "bad"
        with self._lock:
            if self._unchanged(variant, status):
                return "same"
            self._variant, self._status = variant, status
            self._slot = _Newest(self._opts.clock)       # a late picture of the old feed has nowhere to go
            self._decoded, self._scaled = (0, None), (None, b"")
            old = self._box.swap(self._start(variant, status))
        if old is not None:
            old.stop()
        return status

    def _unchanged(self, variant: Optional[Dict[str, Any]], status: str) -> bool:
        """Every key of the variant is compared (id, size, address, port, path, frame limit): the running
        feed was built from them, so a change in any one ends it and starts a new one, and the picture it
        gave is forgotten (the widget shows 'starting' until the new feed delivers).  That includes a change
        of the frame limit alone: the held picture may be larger than the new limit allows."""
        if variant is None or self._variant is None or status != self._status:
            return False
        if status == "ok" and self._box.feed is None:
            return False                                    # the feed was stopped: the same description starts it again
        return variant == self._variant

    def _start(self, variant: Optional[Dict[str, Any]], status: str) -> Optional[_Feed]:
        if variant is None or status != "ok":
            return None
        target = _Target(variant["host"], variant["port"], variant["path"],
                         min(MAX_PICTURE, variant["max_frame_bytes"]))
        feed = _Feed(target, self._slot)
        feed.start()
        return feed

    def stop(self, wait: float = 0.0) -> bool:
        """End the feed.  With ``wait`` > 0, wait that many seconds for the thread; True if it has ended."""
        feed = self._box.swap(None)
        if feed is None:
            return True
        feed.stop()
        if wait > 0:
            feed.join(wait)
        return not feed.is_alive()

    def on_unmount(self) -> None:
        self.stop()

    # -- state for the scene ----------------------------------------------------------------------------
    @property
    def lane(self) -> str:
        """no_bus | unsupported | starting | live | no_signal.  A description with ``live`` false is
        no_signal: the producer says there is nothing to show."""
        with self._lock:
            status, slot = self._status, self._slot
        if status == "unsupported":
            return "unsupported"
        if status == "stopped":
            return "no_signal"
        if status != "ok":
            return "no_bus"
        held = slot.view()
        if held.jpeg is None:
            return "starting"
        age_ms = (self._opts.clock() - held.arrived) * 1000.0
        return "live" if 0 <= age_ms <= self.no_signal_after_ms and not held.undecodable else "no_signal"

    # -- Widget -------------------------------------------------------------------------------------------
    def measure(self, constraints: Constraints) -> Size:
        return Size(min(self._width, constraints.max_width), min(self._height, constraints.max_height))

    def _pixels(self, held: _Held, slot: _Newest) -> Any:
        """The decoded picture (cached for the newest); None, and counted, if it does not decode."""
        seq, pixels = self._decoded
        if seq == held.seq and pixels is not None:
            return pixels
        try:
            pixels = decode_rgb565(held.jpeg)
        except ImportError:
            self.decoder_missing = True
            pixels = None
        except Exception:
            pixels = None
        if pixels is None:
            self.decode_errors += 1
            slot.mark_undecodable(held.seq)
            return None
        self._decoded = (held.seq, pixels)
        return pixels

    def draw(self, canvas: Canvas, rect: Rect) -> None:
        """Black, and on top of it the newest picture if the feed is live."""
        canvas.save()
        try:
            canvas.clear_shadow()               # the caller's shadow is not the picture's (nor its black ground's)
            canvas.set_fill_color(0, 0, 0, 255)
            canvas.fill_rect(rect.x, rect.y, rect.w, rect.h)
            box = _rect_ints(rect)
            if box is not None and self.lane == "live":
                self._draw_picture(canvas, box)
        finally:
            canvas.restore()

    def _draw_picture(self, canvas: Canvas, box: Tuple[int, int, int, int]) -> None:
        with self._lock:
            slot = self._slot
        held = slot.view()
        pixels = self._pixels(held, slot) if held.jpeg is not None else None
        if pixels is None:
            return
        ph, pw = pixels.shape
        placed = fit_rect(box, pw, ph, self.fit)
        if placed is None:
            return
        rx, ry, rw, rh = box
        xs, ys = max(rx, placed[0], -MAX_POS), max(ry, placed[1], -MAX_POS)       # blit_rows takes -MAX_POS .. MAX_POS
        xe, ye = min(rx + rw, placed[0] + placed[2], xs + MAX_POS), min(ry + rh, placed[1] + placed[3], ys + MAX_POS)
        if xs > MAX_POS or ys > MAX_POS:
            return                                  # a rectangle that far out shows nothing: no work for it
        if xs >= xe or ys >= ye or (xe - xs) * (ye - ys) > MAX_OUTPUT_PIXELS:
            return
        view = (xs, ys, xe - xs, ye - ys)
        key = (held.seq, placed, view)
        if self._scaled[0] != key:
            self._scaled = (key, scale_rows(pixels, placed, view))
        canvas.blit_rows(xs, ys, PixelRows(view[2], view[3], PIXEL_RGB565BE, self._scaled[1]))
