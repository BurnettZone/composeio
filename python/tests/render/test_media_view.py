"""
The media_view widget (python/composeio/render/widgets/media_view.py) against feeds on 127.0.0.1.

Every feed here is a small HTTP listener of the test itself on a free port, so a test can make it behave
badly: stall, send for ever, name a picture of the wrong size, close at once, answer with a redirect.
Waits are on events with a deadline; where the widget has no event (its lane), a predicate is polled
every few milliseconds with a deadline.  No test sleeps for a fixed time.  The tests do not use Pillow:
pictures are made and read back with Skia, which the render tier already needs.
"""

from __future__ import annotations

import ast
import errno
import gc
import inspect
import ipaddress
import json
import os
import select
import socket
import socketserver
import struct
import sys
import threading
import time
import types
from dataclasses import FrozenInstanceError
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
import skia

HERE = os.path.dirname(os.path.abspath(__file__))
PY_ROOT = os.path.abspath(os.path.join(HERE, os.pardir, os.pardir))
if PY_ROOT not in sys.path:
    sys.path.insert(0, PY_ROOT)

from composeio.render.skia_backend import SkiaCanvas  # noqa: E402
from composeio.render.canvas import GradientStop  # noqa: E402
from composeio.render.widget import Constraints, Rect  # noqa: E402
from composeio.render.widgets import media_view as mv  # noqa: E402
from composeio.render.widgets.media_view import (  # noqa: E402
    MediaViewOptions, MediaViewWidget, choose_variant, fit_rect, jpeg_size, parse_http_url, scale_rows)

def dotted(*octets) -> str:
    """An address from its four parts (so that no private address stands written out in this file)."""
    return ".".join(str(o) for o in octets)


LAN = dotted(10, 0, 0, 5)       # an address inside the allowed ranges
LAN2 = dotted(10, 0, 0, 6)
DEADLINE = 10.0         # the longest any one wait may take
MULTI = "multipart/x-mixed-replace; boundary=frame"


# ---- pictures --------------------------------------------------------------------------------------------

def encode(rgb: np.ndarray, fmt=skia.EncodedImageFormat.kJPEG) -> bytes:
    h, w, _ = rgb.shape
    rgba = np.dstack([rgb, np.full((h, w), 255, np.uint8)])
    image = skia.Image.fromarray(np.ascontiguousarray(rgba), colorType=skia.ColorType.kRGBA_8888_ColorType)
    return bytes(image.encodeToData(fmt, 95))


def scene(w=96, h=64, n=0) -> np.ndarray:
    """Four coloured quarters and, in the bottom row, the picture number n (0..255) in eight blocks."""
    a = np.zeros((h, w, 3), np.uint8)
    a[:, :] = (40, 90, 200)
    a[: h // 2, : w // 2] = (230, 40, 40)
    a[h // 2:, w // 2:] = (240, 240, 60)
    for i in range(8):
        a[h - 12: h - 4, 4 + i * 8: 4 + i * 8 + 6] = (255, 255, 255) if (n >> i) & 1 else (0, 0, 0)
    return a


def jpeg(w=96, h=64, n=0) -> bytes:
    return encode(scene(w, h, n))


def picture_id(data: bytes) -> int:
    px = mv.decode_rgb565(data)
    h = px.shape[0]
    return sum((1 << i) for i in range(8) if (px[h - 8, 4 + i * 8 + 3] >> 11) > 16)


def rgb_of(c: SkiaCanvas) -> np.ndarray:
    return c._surface.makeImageSnapshot().toarray(colorType=skia.ColorType.kRGBA_8888_ColorType)[:, :, :3]


def make_canvas(w, h) -> SkiaCanvas:
    c = SkiaCanvas()
    c.create_surface(w, h)
    c.set_fill_color(0, 0, 0, 255)
    c.fill_rect(0, 0, w, h)
    return c


def expected(data: bytes, box, shape) -> np.ndarray:
    """What a canvas of `shape` (h, w) shows for the picture `data` in `box`: written without the widget's
    code for scaling (exact fractions, one pixel at a time)."""
    px = mv.decode_rgb565(data)
    ph, pw = px.shape
    placed = fit_rect(box, pw, ph, expected.fit)
    dx0, dy0, dw, dh = placed
    out = np.zeros(shape + (3,), np.uint8)
    rx, ry, rw, rh = box
    for y in range(max(ry, 0), min(ry + rh, shape[0])):
        for x in range(max(rx, 0), min(rx + rw, shape[1])):
            if not (dx0 <= x < dx0 + dw and dy0 <= y < dy0 + dh):
                continue
            sy = int((Fraction(2 * (y - dy0) + 1) * ph) // (2 * dh))
            sx = int((Fraction(2 * (x - dx0) + 1) * pw) // (2 * dw))
            v = int(px[sy, sx])
            r5, g6, b5 = v >> 11, (v >> 5) & 63, v & 31
            out[y, x] = (r5 << 3 | r5 >> 2, g6 << 2 | g6 >> 4, b5 << 3 | b5 >> 2)
    return out


expected.fit = "contain"


# ---- a feed of the test's own ----------------------------------------------------------------------------

def part(h, data: bytes, length=None) -> None:
    n = len(data) if length is None else length
    h.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % n + data + b"\r\n")
    h.wfile.flush()


def head(h, ctype=MULTI, status=200, extra=()) -> None:
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    for k, v in extra:
        h.send_header(k, v)
    h.end_headers()


def hold(h, srv, secs=DEADLINE) -> bool:
    """Wait until the client closes (True), the feed is shut (False) or `secs` pass (False)."""
    end = time.monotonic() + secs
    while not srv.stop.is_set() and time.monotonic() < end:
        ready, _, _ = select.select([h.connection], [], [], 0.02)
        if ready and not h.connection.recv(1):
            return True
    return False


class QuietServer(ThreadingHTTPServer):
    """The test feed's server.  HTTPServer.server_bind asks socket.getfqdn(host) for the server's name, which is a
    reverse name lookup; nothing here needs the name, so the bind is TCPServer's alone."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[0], self.server_address[1]


class Feed:
    """A listener on 127.0.0.1.  `behave(handler, feed, index)` decides what each connection gets."""

    def __init__(self, behave):
        self.behave = behave
        self.stop = threading.Event()
        self.times = []                         # monotonic time of each connection
        self.closed = []                        # one Event for each connection: set when its handler ends
        self.paths = []
        self.hosts = []                         # the Host header of each request
        self.reached = threading.Event()
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_GET(self):
                with outer.lock:
                    idx = len(outer.times)
                    outer.times.append(time.monotonic())
                    outer.closed.append(threading.Event())
                    outer.paths.append(self.path)
                    outer.hosts.append(self.headers.get("Host"))
                try:
                    outer.behave(self, outer, idx)
                except OSError:
                    pass
                finally:
                    outer.closed[idx].set()

        self.httpd = QuietServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def url(self, path="/feeds/example.mjpeg") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def description(self, url=None, w=96, h=64, max_frame_bytes=40000, live=True) -> str:
        return json.dumps({"schema": "composeio.media/1", "live": live, "updated_at": 1.0, "variants": [
            {"id": "lane", "codec": "jpeg", "width": w, "height": h, "max_fps": 30,
             "max_frame_bytes": max_frame_bytes, "transport": {"kind": "bus", "lane": "camera"}},
            {"id": "http", "codec": "jpeg", "width": w, "height": h, "max_fps": 30,
             "max_frame_bytes": max_frame_bytes, "transport": {"kind": "http-mjpeg", "url": url or self.url()}}]})

    def wait_connections(self, n, secs=DEADLINE) -> bool:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if len(self.times) >= n:
                return True
            time.sleep(0.002)
        return len(self.times) >= n

    def close(self):
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def still(data: bytes):
    """one picture, then the connection stays open"""
    def behave(h, srv, idx):
        head(h)
        part(h, data)
        hold(h, srv)
    return behave


@pytest.fixture
def feeds():
    made, widgets = [], []

    def feed(behave):
        f = Feed(behave)
        made.append(f)
        return f

    def widget(f, descriptor=None, **opts):
        w = MediaViewWidget("view", descriptor if descriptor is not None else f.description(), MediaViewOptions(**opts))
        widgets.append(w)
        return w

    feed.widget = widget
    yield feed
    for w in widgets:
        w.stop(2.0)
    for f in made:
        f.close()


def wait_for(pred, secs=DEADLINE) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.002)
    return pred()


def live(w) -> bool:
    return wait_for(lambda: w.lane == "live")


LONG = {"no_signal_after_ms": 600000}


# ---- no test of this file can reach the network ----------------------------------------------------------------------------

def _is_address(host) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except (ValueError, TypeError):
        return False


class _NetworkGuard:
    """What the guard refuses, and what it has noted.  It holds the real calls it stands in front of."""

    def __init__(self) -> None:
        self.noted: list = []
        self.own_ports: set = set()
        self.real = {name: getattr(socket.socket, name) for name in ("bind", "connect", "connect_ex")}
        self.real_info, self.real_addr = socket.getaddrinfo, socket.gethostbyaddr

    def bind(self, sock, address):
        out = self.real["bind"](sock, address)
        if isinstance(address, tuple) and address and address[0] == "127.0.0.1":
            self.own_ports.add(sock.getsockname()[1])
        return out

    def _may_connect(self, address) -> bool:
        ok = isinstance(address, tuple) and len(address) >= 2
        return ok and address[0] == "127.0.0.1" and address[1] in self.own_ports

    def connect(self, sock, address):
        if not self._may_connect(address):
            self.noted.append(("connect", repr(address)))
            raise ConnectionRefusedError(errno.ECONNREFUSED, "network guard: no connection to " + repr(address))
        return self.real["connect"](sock, address)

    def connect_ex(self, sock, address):
        if not self._may_connect(address):
            self.noted.append(("connect", repr(address)))
            return errno.ECONNREFUSED
        return self.real["connect_ex"](sock, address)

    def refuse_name(self, host):
        self.noted.append(("lookup", repr(host)))
        raise socket.gaierror(socket.EAI_NONAME, "network guard: no name lookup of " + repr(host))

    def getaddrinfo(self, host, *args, **kwargs):
        if not _is_address(host):
            self.refuse_name(host)
        return self.real_info(host, *args, **kwargs)

    def by_name(self, host, *args, **kwargs):
        self.refuse_name(host)

    def by_address(self, host, *args, **kwargs):
        self.refuse_name(host)                   # a reverse lookup, 127.0.0.1 too: socket.getfqdn makes one

    def install(self, monkeypatch) -> None:
        for name in ("bind", "connect", "connect_ex"):
            method = getattr(self, name)
            monkeypatch.setattr(socket.socket, name, lambda sock, address, method=method: method(sock, address))
        monkeypatch.setattr(socket, "getaddrinfo", self.getaddrinfo)
        for name in ("gethostbyname", "gethostbyname_ex", "getnameinfo"):
            monkeypatch.setattr(socket, name, self.by_name)
        monkeypatch.setattr(socket, "gethostbyaddr", self.by_address)


@pytest.fixture(autouse=True)
def no_outside_network(monkeypatch):
    """A connection to anything but a listener this test bound itself on 127.0.0.1, and any lookup of a name that
    is not an address already, is refused BEFORE the system call (so no packet and no mDNS or DNS query leaves the
    machine), noted, and fails the test at its end whatever the code under test did with the refusal.  A feed
    thread swallows errors, so the noting is what makes the test fail.  The fixture's value is the list of notes."""
    guard = _NetworkGuard()
    guard.install(monkeypatch)
    yield guard.noted
    assert guard.noted == [], "the test reached for the network: " + repr(guard.noted)


def test_the_network_guard_refuses_names_and_outside_addresses_before_any_packet(no_outside_network):
    noted = no_outside_network
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("cam-one.local", 80)
    with pytest.raises(socket.gaierror):
        socket.gethostbyname("cam-one.local")
    for host in (dotted(192, 0, 2, 7), dotted(0, 0, 0, 0), "127.0.0.2", "127.0.0.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(0.5)
            with pytest.raises(ConnectionRefusedError):          # also 127.0.0.1 on a port no listener of ours owns
                s.connect((host, 9))
            assert s.connect_ex((host, 9)) == errno.ECONNREFUSED
        finally:
            s.close()
    assert len(noted) == 2 + 2 * 4
    assert all(kind in ("lookup", "connect") for kind, _ in noted)
    noted.clear()                                                # these refusals were the point of this test


def test_the_network_guard_lets_a_listener_of_the_test_and_numeric_lookups_through(feeds, no_outside_network):
    f = feeds(still(jpeg()))
    c = socket.create_connection(("127.0.0.1", f.port), timeout=2.0)
    c.close()
    assert socket.getaddrinfo("127.0.0.1", f.port, socket.AF_INET, socket.SOCK_STREAM)
    assert no_outside_network == []


# ---- what a description may name ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,ok", [
    ("http://192.0.2.20:8080/feeds/a.mjpeg", True),
    ("http://127.0.0.1/x", True),
    ("http://0.0.0.1/x", True),
    ("http://porch-cam.local/feeds/a.mjpeg", True),
    ("http://porch-cam.local:8081/feeds/a.mjpeg?x=1", True),
    ("http://example.com/x", False),
    ("http://cam/x", False),
    ("http://cam.local.example.com/x", False),
    ("http://300.1.1.1/x", False),
    ("http://010.1.1.1/x", False),                      # a leading zero reads as octal in some resolvers
    ("http://1.2.3/x", False),
    ("http://1.2.3.4.5/x", False),
    ("http://\u0661\u0662\u0663.1.1.1/x", False),       # digits of another script
    ("http://192.0.2.1:0/x", False),
    ("http://192.0.2.1:65536/x", False),
    ("http://192.0.2.1:99999/x", False),
    ("http://user@192.0.2.1/x", False),
    ("http://192.0.2.1@evil.local/x", False),
    ("https://192.0.2.1/x", False),
    ("HTTP://192.0.2.1/x", False),
    ("ftp://192.0.2.1/x", False),
    ("//192.0.2.1/x", False),
    ("http://192.0.2.1", False),
    ("http://[::1]/x", False),
    ("http://192.0.2.1/x\n", False),                    # a trailing line end is not part of the address
    ("http://192.0.2.1/x y", False),
    ("http://192.0.2.1/x#f", False),
    ("http://192.0.2.1/\\x", False),
    ("http://192.0.2.1/caf\u00e9", False),
    ("http://192.0.2.1/x\x00", False),
    ("http://" + "a" * 64 + ".local/x", False),
    (None, False),
    (5, False),
    (b"http://192.0.2.1/x", False),
])
def test_variant_url_forms(url, ok):
    assert (parse_http_url(url) is not None) is ok


def test_url_parts():
    assert parse_http_url("http://192.0.2.9:8081/a/b?c=1") == ("192.0.2.9", 8081, "/a/b?c=1")
    assert parse_http_url("http://cam.local/a") == ("cam.local", 80, "/a")


def good(**v):
    base = {"id": "r", "codec": "jpeg", "width": 96, "height": 64, "max_fps": 30, "max_frame_bytes": 40000,
            "transport": {"kind": "http-mjpeg", "url": f"http://{LAN}/f"}}
    base.update(v)
    return {"schema": "composeio.media/1", "live": True, "updated_at": 1.0, "variants": [base]}


def test_choose_variant_statuses():
    assert choose_variant(good())[0] == "ok"
    assert choose_variant(json.dumps(good()).encode())[0] == "ok"
    assert choose_variant(good(transport={"kind": "http-mjpeg", "url": "http://example.com/x"}))[0] == "unsupported"
    assert choose_variant(good(codec="h264"))[0] == "unsupported"
    assert choose_variant(good(transport={"kind": "bus", "lane": "camera"}))[0] == "unsupported"
    assert choose_variant(good(transport={"kind": "bus"}))[0] == "bad"      # a bus transport with no lane
    assert choose_variant(good(width=15))[0] == "ok"                 # the library allows 1 to 16384; was unsupported
    assert choose_variant(good(height=1025))[0] == "unsupported"      # allowed by the library, too big for this tier
    for wrong in (dict(width=True), dict(width=96.0), dict(max_frame_bytes=0), dict(max_frame_bytes=True)):
        assert choose_variant(good(**wrong))[0] == "bad", wrong        # the library refuses the whole description
    assert choose_variant(good(), max_frame_bytes=39999)[0] == "unsupported"
    assert choose_variant(good(), max_frame_bytes=40000)[0] == "ok"
    for gone in (None, "", "null", "{}", {}, b"{}"):
        assert choose_variant(gone)[0] == "gone"
    for bad in ("not json", "[1]", 5, ["x"], {"schema": "composeio.media/1", "live": True},
                {"schema": "composeio.media/1", "live": True, "variants": []},
                {"schema": "composeio.media/1", "live": True, "variants": [5]},
                {"schema": "composeio.media/1", "live": True, "variants": [good()["variants"][0]] * 9}):
        assert choose_variant(bad)[0] == "bad", bad
    assert choose_variant("[" * 5000)[0] == "bad"                     # nested too deep for the parser: refused as malformed
    assert choose_variant("[" * 1000)[0] == "bad"
    other = good()
    other["schema"] = "composeio.media/2"
    assert choose_variant(other)[0] == "unsupported"
    assert choose_variant(good(), 0)[1]["host"] == LAN


def variant(vid, w=96, h=64, fps=30, url=None, **more):
    v = {"id": vid, "codec": "jpeg", "width": w, "height": h, "max_fps": fps, "max_frame_bytes": 40000,
         "transport": {"kind": "http-mjpeg", "url": url or f"http://{LAN}/{vid}"}}
    v.update(more)
    return v


def described(*variants):
    return {"schema": "composeio.media/1", "live": True, "updated_at": 1.0, "variants": list(variants)}


def chosen(*variants, cap=0):
    status, got = choose_variant(described(*variants), cap)
    return got["id"] if status == "ok" else status


def test_the_largest_area_wins_then_the_highest_rate_then_the_earliest():
    assert chosen(variant("small", 96, 64), variant("big", 128, 96)) == "big"
    assert chosen(variant("big", 128, 96), variant("small", 96, 64)) == "big"
    assert chosen(variant("wide", 160, 40), variant("tall", 80, 90)) == "tall"       # 6400 against 7200: area, not a side
    assert chosen(variant("a", fps=5), variant("b", fps=30), variant("c", fps=15)) == "b"
    assert chosen(variant("a", fps=30), variant("b", fps=30), variant("c", fps=30)) == "a"       # equal: the earliest
    assert chosen(variant("a", 96, 64, fps=60), variant("b", 128, 96, fps=1)) == "b"            # area before rate
    assert chosen(variant("a", 96, 64), variant("b", 96, 64)) == "a"                              # no rates: the earliest
    assert chosen(variant("one")) == "one"


def test_a_missing_or_wrong_rate_refuses_the_whole_description():
    """The library requires max_fps above 0 and at most 240 in every variant: one wrong variant beside a good
    one makes the description bad (it used to count as the lowest rate)."""
    for wrong in (0, -3, 241, "30", None, True, False, [30], {"x": 1}, float("nan"), float("inf"), 1e999):
        assert chosen(variant("bad", fps=wrong), variant("slow", fps=0.5)) == "bad", wrong
    missing = variant("none")
    del missing["max_fps"]
    assert chosen(missing, variant("slow", fps=0.5)) == "bad"
    assert chosen(variant("a", fps=240), variant("b", fps=239.5)) == "a"                 # the edge is a rate


def test_only_variants_this_tier_can_play_take_part_in_the_choice():
    big_but_public = variant("pub", 1024, 1024, fps=30, url="http://example.com/x")
    big_but_h264 = variant("h264", 1024, 1024, fps=30, codec="h264")
    big_over_limit = variant("heavy", 1024, 1024, fps=30, max_frame_bytes=200000)
    assert chosen(big_but_public, big_but_h264, variant("ok", 96, 64)) == "ok"
    assert chosen(variant("ok", 96, 64), big_over_limit, cap=40000) == "ok"           # the limit of the caller
    assert chosen(variant("ok", 96, 64), big_over_limit) == "heavy"                    # no limit given
    assert chosen(big_but_public, big_but_h264) == "unsupported"
    assert chosen(variant("pub2", url=f"http://{dotted(8, 8, 8, 8)}/x"), variant("lan", 16, 16)) == "lan"


def sized(total):
    """A description whose compact JSON is exactly ``total`` bytes: as few variants as hold it, urls padded."""
    for n in range(1, 9):
        vs = [variant(f"v{i}") for i in range(n)]
        d = described(*vs)
        need = total - len(json.dumps(d, separators=(",", ":")))
        if 0 <= need <= 400 * n:
            break
    for v in vs:
        add = min(need, 400)
        v["transport"]["url"] += "p" * add
        need -= add
    assert need == 0
    assert len(json.dumps(d, separators=(",", ":")).encode()) == total
    return d


def test_description_size_limit_is_4096_bytes_of_compact_json():
    """The library's limit: the compact JSON, not the text.  Between 1025 and 4096 bytes used to be refused."""
    text = json.dumps(good())
    assert len(text) < 1024 and choose_variant(text)[0] == "ok"
    assert choose_variant(sized(1025))[0] == "ok" and choose_variant(sized(4096))[0] == "ok"
    assert choose_variant(json.dumps(sized(4096), separators=(",", ":")).encode())[0] == "ok"
    assert choose_variant(sized(4097))[0] == "bad"
    assert choose_variant(json.dumps(sized(1500), indent=2))[0] == "ok"       # spaces do not count
    assert choose_variant(b"\xff" * 400)[0] == "bad"                          # not UTF-8


def test_the_widget_reads_a_description_as_the_library_does():
    """What the library's parser refuses, the widget calls bad (it keeps what it had); only a foreign
    schema is unsupported.  Each of these was accepted before."""
    def without(key):
        d = good()
        del d[key]
        return d

    def in_variant(**more):
        d = good()
        d["variants"][0].update(more)
        return d

    twin = good()["variants"][0]
    refused = {
        "no updated_at": without("updated_at"),
        "an unknown key": dict(good(), name="x"),
        "an unknown key in a variant": in_variant(note="x"),
        "max_fps 0": in_variant(max_fps=0),
        "one broken variant beside a good one": described(variant("a", width="x"), variant("b")),
        "one unknown codec beside a good one": described(variant("a", codec="av1"), variant("b")),
        "one unknown transport beside a good one": described(
            variant("a", transport={"kind": "webrtc", "url": "x"}), variant("b")),
        "two variants with one id": described(twin, twin),
        "an id with a dash": in_variant(id="a-b"),
        "a url with a query key token": in_variant(
            transport={"kind": "http-mjpeg", "url": f"http://{LAN}/f?token=x"}),
        "a url with a login": in_variant(transport={"kind": "http-mjpeg", "url": f"http://u:p@{LAN}/f"}),
        "a url with a fragment": in_variant(transport={"kind": "http-mjpeg", "url": f"http://{LAN}/f#x"}),
        "a duplicate key in the text": json.dumps(good()).replace('"live": true', '"live": false, "live": true'),
    }
    for label, value in refused.items():
        assert choose_variant(value)[0] == "bad", label
    assert choose_variant(json.dumps(good()))[0] == "ok"
    # the control for the text case: the same text without the duplicate is accepted
    assert choose_variant(json.dumps(good()).replace('"live": true', '"live": false'))[0] == "stopped"


def test_a_foreign_schema_is_unsupported_before_its_keys_are_looked_at():
    """The schema is looked at before the keys (a later version may add or drop keys), but after the text as a
    whole: a later version that is too big, not JSON or has a duplicate key is bad, not unsupported."""
    other = good()
    other["schema"] = "composeio.media/2"
    assert choose_variant(other)[0] == "unsupported"
    assert choose_variant(dict(other, extra=1))[0] == "unsupported"
    without_stamp = dict(other)
    del without_stamp["updated_at"]
    assert choose_variant(without_stamp)[0] == "unsupported"
    assert choose_variant(json.dumps(without_stamp).encode())[0] == "unsupported"
    too_big = dict(other, note="x" * 5000)
    assert choose_variant(too_big)[0] == "bad" and choose_variant(json.dumps(too_big))[0] == "bad"
    twice = '{"schema": "composeio.media/2", "schema": "composeio.media/2", "live": true}'
    assert choose_variant(twice)[0] == "bad" and choose_variant(twice.encode())[0] == "bad"
    missing = good()
    del missing["schema"]
    assert choose_variant(missing)[0] == "bad"                # no schema at all is a broken description
    assert choose_variant(dict(good(), extra=1))[0] == "bad"  # the control: this version, an unknown key


def test_a_description_the_library_built_is_read():
    from composeio.media import MediaDescriptor
    parsed = MediaDescriptor.parse(good())
    status, got = choose_variant(parsed)
    assert (status, got["host"], got["id"]) == ("ok", LAN, "r")
    stopped = MediaDescriptor.parse(dict(good(), live=False))
    assert choose_variant(stopped)[0] == "stopped"


def test_the_gone_forms_are_looked_at_first():
    for gone in (None, "", "null", "{}", {}, b"", b"null", b"{}", "  null ", " {} ", b" \n{}\n", "\t"):
        assert choose_variant(gone) == ("gone", None), gone


def test_an_empty_object_or_null_is_gone_with_any_json_white_space(feeds):
    spaces = (" ", "\t", "\n", "\r", " \r\n\t ")
    forms = ["{%s}" % s for s in spaces] + ["%s{}%s" % (s, s) for s in spaces] + ["%snull%s" % (s, s) for s in spaces]
    forms += ["{ \n }", " \n{\t}\r ", "\r\n", "{" + " " * 100000 + "}"]
    for text in forms:
        assert choose_variant(text) == ("gone", None), repr(text[:20])
        assert choose_variant(text.encode("utf-8")) == ("gone", None), repr(text[:20])
        assert choose_variant(bytearray(text.encode("utf-8"))) == ("gone", None), repr(text[:20])


def test_text_that_only_looks_empty_is_bad_not_gone():
    for text in ("{}x", "x{}", "{ , }", "{,}", "nullx", "null null", "[ ]", "[]", "{ } {}", "{}{}", "{ \x0b}",
                 "{\u00a0}", "{ \"a\": 1 }", "nul l", "{ } ,", "NULL", "{" + " " * 100000 + "x}"):
        for value in (text, text.encode("utf-8")):
            assert choose_variant(value)[0] == "bad", repr(text[:20])


def test_white_space_that_is_not_json_white_space_outside_an_empty_object_or_null_is_bad_not_gone():
    """A vertical tab, a form feed, a no-break space and the like are white space to ``str.strip`` but not to JSON:
    round ``{}`` or ``null`` they make the text bad (the widget keeps its feed), as text and as UTF-8 bytes."""
    for char in ("\x0b", "\x0c", "\x1c", "\x85", "\xa0", "\u2028", "\u3000"):
        for core in ("{}", "null"):
            for text in (char + core, core + char, char + core + char):
                for value in (text, text.encode("utf-8"), bytearray(text.encode("utf-8"))):
                    assert choose_variant(value) == ("bad", None), repr(text)


def test_a_running_feed_ends_when_the_description_becomes_an_empty_object_with_a_space(feeds):
    for empty in ("{ }", "{\n}", b"{ }"):
        f = feeds(still(jpeg()))
        w = feeds.widget(f, **LONG)
        try:
            assert live(w)
            running = w._box.feed
            assert w.on_descriptor(empty) == "gone"
            assert w.lane == "no_bus" and w._box.feed is None
            running.join(DEADLINE)
            assert not running.is_alive()
        finally:
            w.stop(2.0)


def test_addresses_are_dropped_before_the_choice_so_a_public_one_never_wins_or_plays():
    public = dotted(8, 8, 8, 8)
    big_public = variant("pub", 1000, 1000, fps=60, url=f"http://{public}/f")
    small_home = variant("home", 96, 64)
    assert chosen(big_public, small_home) == "home"
    assert chosen(small_home, big_public) == "home"
    assert chosen(big_public) == "unsupported"
    assert chosen(variant("secure", 500, 500, url=f"https://{LAN}/f"), small_home) == "home"
    assert chosen(variant("secure", 500, 500, url=f"https://{LAN}/f")) == "unsupported"


def test_the_cap_of_the_caller_and_the_library_limit_bound_the_frame():
    heavy = variant("heavy", 200, 200, max_frame_bytes=200000)
    light = variant("light", 96, 64, max_frame_bytes=30000)
    assert chosen(heavy, light) == "heavy"
    assert chosen(heavy, light, cap=100000) == "light"
    assert chosen(heavy, cap=100000) == "unsupported"
    assert chosen(variant("max", 96, 64, max_frame_bytes=16777216)) == "max"


def test_the_chosen_variant_keeps_what_the_feed_is_built_from():
    status, got = choose_variant(described(variant("v", url=f"http://{LAN}:8081/a/b?c=1")))
    assert (status, got) == ("ok", {"id": "v", "width": 96, "height": 64, "host": LAN, "port": 8081,
                                     "path": "/a/b?c=1", "max_frame_bytes": 40000})


def test_a_new_updated_at_alone_restarts_nothing(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    thread = w._box.feed
    later = json.loads(f.description())
    later["updated_at"] = 2.0
    assert w.on_descriptor(later) == "same"
    assert w._box.feed is thread and thread.is_alive() and w.lane == "live"
    later["variants"][1]["max_fps"] = 31             # a rate is not part of what the feed is built from
    assert w.on_descriptor(later) == "same"
    later["variants"][1]["max_frame_bytes"] = 40001   # the frame limit is
    assert w.on_descriptor(later) == "ok"
    assert w._box.feed is not thread


# ---- the picture ------------------------------------------------------------------------------------------

def test_jpeg_size_reads_the_frame_header():
    for w, h in ((96, 64), (1, 1), (1024, 16), (16, 1024), (1025, 16), (2000, 40)):
        assert jpeg_size(jpeg(w, h)) == (w, h)
    assert mv.acceptable_picture(jpeg(1024, 16)) and not mv.acceptable_picture(jpeg(1025, 16))
    assert not mv.acceptable_picture(jpeg(16, 1025))


@pytest.mark.parametrize("data", [
    b"", b"\xff\xd8", b"\xff\xd8\xff", b"not a picture at all", b"\x89PNG\r\n\x1a\n" + b"\0" * 40,
    encode(scene(), skia.EncodedImageFormat.kPNG), b"\xff\xd8\xff\xda\x00\x02" + b"\0" * 20,
    b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x10\x00", bytes(range(256)) * 4, b"\xff\xd8" + b"\xff\xe0\x00\x02" * 200,
    b"\x00\x00" + jpeg()[2:], b"\xff\xd9" + jpeg()[2:], b"\xd8\xff" + jpeg()[2:], b"\x00" + jpeg(),
])
def test_what_is_not_a_picture_is_not_accepted(data):
    assert not mv.acceptable_picture(data)


def test_a_zero_sized_frame_is_not_accepted():
    data = bytearray(jpeg())
    i = data.index(b"\xff\xc0") if b"\xff\xc0" in data else data.index(b"\xff\xc2")
    data[i + 5:i + 9] = b"\x00\x00\x00\x00"
    assert jpeg_size(bytes(data)) == (0, 0) and not mv.acceptable_picture(bytes(data))


def test_fit_rect():
    assert fit_rect((0, 0, 200, 64), 96, 64, "contain") == (52, 0, 96, 64)
    assert fit_rect((10, 20, 100, 40), 96, 64, "cover") == (10, 6, 100, 67)
    assert fit_rect((0, 0, 96, 64), 96, 64, "contain") == (0, 0, 96, 64)
    assert fit_rect((0, 0, 0, 64), 96, 64, "contain") is None
    assert fit_rect((0, 0, 96, 64), 0, 64, "contain") is None
    assert fit_rect((0, 0, 1, 1), 1000, 1000, "cover") == (0, 0, 1, 1)


def test_scale_rows_is_nearest_with_the_high_byte_first():
    px = np.array([[0x1234, 0xABCD], [0x0001, 0xFF00]], dtype=np.uint16)
    assert scale_rows(px, (0, 0, 2, 2), (0, 0, 2, 2)) == bytes([0x12, 0x34, 0xAB, 0xCD, 0x00, 0x01, 0xFF, 0x00])
    big = scale_rows(px, (10, 10, 4, 4), (10, 10, 4, 4))
    assert big[:8] == bytes([0x12, 0x34] * 2 + [0xAB, 0xCD] * 2) and len(big) == 32
    part_only = scale_rows(px, (10, 10, 4, 4), (12, 11, 2, 2))      # the right half, rows 1..2 of the 4 x 4
    assert part_only == bytes([0xAB, 0xCD, 0xAB, 0xCD, 0xFF, 0x00, 0xFF, 0x00])
    assert scale_rows(px, (0, 0, 1, 1), (0, 0, 1, 1)) == bytes([0xFF, 0x00])   # shrinking takes the pixel after the centre


# ---- the widget draws what the feed sends ---------------------------------------------------------------------

def test_widget_draws_the_picture_exactly(feeds):
    data = jpeg()
    f = feeds(still(data))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    expected.fit = "contain"
    assert np.array_equal(rgb_of(c), expected(data, (0, 0, 96, 64), (64, 96)))
    assert rgb_of(c)[5, 5].tolist() != [0, 0, 0]
    assert f.paths == ["/feeds/example.mjpeg"]
    assert w.decode_errors == 0


def test_contain_leaves_bars_and_cover_fills_the_rectangle_only(feeds):
    data = jpeg()
    f = feeds(still(data))
    w = feeds.widget(f, width=200, height=64, **LONG)
    assert live(w)
    c = make_canvas(200, 64)
    w.draw(c, Rect(0, 0, 200, 64))
    expected.fit = "contain"
    got = rgb_of(c)
    assert not got[:, :52].any() and not got[:, 148:].any()
    assert np.array_equal(got, expected(data, (0, 0, 200, 64), (64, 200)))
    w2 = feeds.widget(f, fit="cover", **LONG)
    assert live(w2)
    c2 = make_canvas(130, 90)
    w2.draw(c2, Rect(10, 20, 100, 40))                      # a rectangle inside a larger surface
    expected.fit = "cover"
    got2 = rgb_of(c2)
    assert np.array_equal(got2, expected(data, (10, 20, 100, 40), (90, 130)))
    mask = np.ones(got2.shape[:2], bool)
    mask[20:60, 10:110] = False
    assert not got2[mask].any()                             # nothing outside the rectangle
    assert (got2[20:60, 10:110].sum(axis=2) > 0).mean() > 0.95


def test_the_picture_size_in_the_feed_decides_not_the_one_in_the_description(feeds):
    data = jpeg(48, 32)                                     # the description says 96 x 64
    f = feeds(still(data))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    expected.fit = "contain"
    assert np.array_equal(rgb_of(c), expected(data, (0, 0, 96, 64), (64, 96)))


def test_draws_through_blit_rows_and_leaves_the_canvas_state(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    seen = []

    class Spy(SkiaCanvas):
        def blit_rows(self, x, y, rows):
            seen.append((x, y, rows.w, rows.h, rows.format, len(rows.data)))
            return super().blit_rows(x, y, rows)

    c = Spy()
    c.create_surface(120, 80)
    depth = []
    c_save, c_restore = c.save, c.restore
    c.save = lambda: (depth.append(1), c_save())[1]
    c.restore = lambda: (depth.append(-1), c_restore())[1]
    w.draw(c, Rect(5, 5, 96, 64))
    assert seen == [(5, 5, 96, 64, "rgb565be", 96 * 64 * 2)]
    assert sum(depth) == 0 and depth[0] == 1


def test_banded_passes_equal_one_pass(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    one = make_canvas(150, 100)
    w.draw(one, Rect(5, 5, 140, 90))

    class Banded(SkiaCanvas):
        lo = hi = 0

        def get_row_window(self):
            return (self.lo, self.hi)

    b = Banded()
    b.create_surface(150, 100)
    b.set_fill_color(0, 0, 0, 255)
    b.fill_rect(0, 0, 150, 100)
    for lo in range(0, 100, 16):
        b.lo, b.hi = lo, min(lo + 15, 99)
        b.save()
        b.clip_rect(0, b.lo, 150, b.hi - b.lo + 1)           # a banded backend draws nothing outside its band
        w.draw(b, Rect(5, 5, 140, 90))
        b.restore()
    assert np.array_equal(rgb_of(one), rgb_of(b))


def test_a_scaled_draw_still_lands_in_the_scaled_rectangle(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = make_canvas(200, 140)
    c.save()
    c.scale(2, 2)                                           # the engine draws a scaled widget like this
    w.draw(c, Rect(10, 10, 48, 32))
    c.restore()
    got = rgb_of(c)
    assert got[20:84, 20:116].any() and not got[:20].any() and not got[:, :20].any()
    assert not got[84:].any() and not got[:, 116:].any()


def test_degenerate_rectangles_draw_black_or_nothing(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = make_canvas(40, 40)
    for r in (Rect(0, 0, 0, 0), Rect(0, 0, -5, 10), Rect(float("nan"), 0, 10, 10), Rect(0, 0, float("inf"), 10),
              Rect(1e18, 1e18, 1e18, 1e18), Rect(0, 0, 0.5, 0.5), Rect(-1e9, -1e9, 2e9, 2e9)):
        w.draw(c, r)                                         # none of these may raise or allocate for ever
    assert w.measure(Constraints(50, 20)).width == 50 and w.measure(Constraints(1000, 1000)).height == 360


# ---- states: nothing, unsupported, a new address -----------------------------------------------------------------

def test_no_description_is_black_and_a_new_description_replaces_the_feed(feeds):
    first = jpeg(n=1)
    f1 = feeds(still(first))
    f2 = feeds(lambda h, srv, i: (head(h), hold(h, srv)))     # a feed that never sends a picture
    w = MediaViewWidget("view", None)
    try:
        assert w.lane == "no_bus"
        c = make_canvas(96, 64)
        w.draw(c, Rect(0, 0, 96, 64))
        assert not rgb_of(c).any()
        assert w.on_descriptor(f1.description()) == "ok"
        assert wait_for(lambda: w.lane == "live")
        assert w.on_descriptor(f1.description()) == "same"
        old = w._box.feed
        assert w.on_descriptor(f2.description()) == "ok"
        assert w.lane == "starting"                          # not the first feed's picture
        assert old._halt.is_set()
        old.join(DEADLINE)
        assert not old.is_alive() and f1.closed[0].wait(DEADLINE)
        w.draw(c, Rect(0, 0, 96, 64))
        assert not rgb_of(c).any()
        assert w.on_descriptor(f1.description("http://example.com/x")) == "unsupported"
        assert w.lane == "unsupported" and w._box.feed is None
        assert w.on_descriptor("garbage") == "bad" and w.lane == "unsupported"      # a bad value changes nothing
        assert w.on_descriptor(None) == "gone" and w.lane == "no_bus"
    finally:
        w.stop(2.0)


def test_unmount_and_stop_end_the_feed_and_the_same_description_starts_it_again(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    thread = w._box.feed
    w.on_unmount()
    assert thread._halt.is_set() and f.closed[0].wait(DEADLINE)
    thread.join(DEADLINE)
    assert not thread.is_alive()
    assert w.stop() is True                                  # a second stop is harmless
    assert w.on_descriptor(f.description()) == "ok"          # not "same": nothing runs
    assert f.wait_connections(2) and wait_for(lambda: w._box.feed is not None)


# ---- newest wins, a dead feed is never live, clock steps -------------------------------------------------------------

def test_the_newest_picture_wins_and_numbers_only_rise(feeds):
    done = threading.Event()

    def burst(h, srv, idx):
        head(h)
        for n in range(1, 201):
            part(h, jpeg(96, 64, n))
        done.set()
        hold(h, srv)

    f = feeds(burst)
    w = feeds.widget(f, **LONG)
    seen, last = [], 0
    end = time.monotonic() + DEADLINE
    while time.monotonic() < end:
        held = w._slot.view()
        assert held.seq >= last
        last = held.seq
        if held.jpeg is not None:
            seen.append(picture_id(held.jpeg))
        if done.is_set() and seen and seen[-1] == 200:
            break
        time.sleep(0.001)
    assert seen and seen[-1] == 200
    assert seen == sorted(seen)                              # the held picture never goes back
    assert wait_for(lambda: w._slot.view().seq == 200)       # one counter, one picture: no queue


def test_a_feed_that_never_pauses_keeps_one_picture_and_ends_when_stopped(feeds):
    data = jpeg(32, 24)

    def flood(h, srv, idx):
        head(h)
        while not srv.stop.is_set():
            part(h, data)

    f = feeds(flood)
    w = feeds.widget(f, **LONG)
    assert live(w)
    assert wait_for(lambda: w._slot.view().seq > 300)
    c = make_canvas(32, 24)
    w.draw(c, Rect(0, 0, 32, 24))
    assert rgb_of(c).any()
    assert w.stop(DEADLINE) is True
    assert f.closed[0].wait(DEADLINE)                        # the sender found the connection closed


def test_a_dead_feed_is_never_shown_as_live_and_a_clock_step_changes_nothing(feeds):
    now = [1000.0]
    f = feeds(still(jpeg()))
    w = feeds.widget(f, no_signal_after_ms=500, clock=lambda: now[0])
    assert live(w)
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    assert rgb_of(c).any()
    now[0] += 0.5                                            # 500 ms exactly (both numbers are exact in binary)
    assert w.lane == "live"                                  # at the limit: still live
    now[0] += 0.001
    assert w.lane == "no_signal"
    w.draw(c := make_canvas(96, 64), Rect(0, 0, 96, 64))
    assert not rgb_of(c).any()                               # black, never the old picture
    now[0] -= 1000.0                                         # the clock steps back: not an age below zero
    assert w.lane == "no_signal"
    now[0] += 5000.0
    assert w.lane == "no_signal"


def test_a_new_picture_makes_it_live_again(feeds):
    now = [0.0]
    release = threading.Event()

    def two(h, srv, idx):
        head(h)
        part(h, jpeg(n=1))
        release.wait(DEADLINE)
        part(h, jpeg(n=2))
        hold(h, srv)

    f = feeds(two)
    w = feeds.widget(f, no_signal_after_ms=500, clock=lambda: now[0])
    assert live(w)
    now[0] = 10.0
    assert w.lane == "no_signal"
    release.set()
    assert wait_for(lambda: w._slot.view().seq == 2)
    assert w.lane == "live"                                  # arrived at clock 10.0


def test_a_real_clock_goes_dark_after_the_time(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, no_signal_after_ms=150)
    assert wait_for(lambda: w._slot.view().seq == 1)         # not live(): a slow machine may look only after the 150 ms
    assert wait_for(lambda: w.lane == "no_signal")


# ---- what is not a picture, and what is too big ------------------------------------------------------------------------

def test_pictures_that_are_not_allowed_are_dropped_and_the_next_good_one_shows(feeds):
    png = encode(scene(), skia.EncodedImageFormat.kPNG)
    wide = jpeg(1025, 16)
    junk = bytes(range(200))

    def mixed(h, srv, idx):
        head(h)
        for bad in (png, wide, junk, b"\xff\xd8\xff"):
            part(h, bad)
        part(h, jpeg(n=7))
        hold(h, srv)

    f = feeds(mixed)
    w = feeds.widget(f, **LONG)
    assert live(w)
    assert w._box.feed.rejected == 4 and w._slot.view().seq == 1
    assert picture_id(w._slot.view().jpeg) == 7
    assert len(f.times) == 1                                 # a dropped picture does not cost the connection


def test_only_rejected_pictures_never_make_it_live(feeds):
    png = encode(scene(), skia.EncodedImageFormat.kPNG)
    got = threading.Event()

    def only_bad(h, srv, idx):
        head(h)
        for _ in range(5):
            part(h, png)
        got.set()
        hold(h, srv)

    f = feeds(only_bad)
    w = feeds.widget(f, **LONG)
    assert got.wait(DEADLINE) and wait_for(lambda: w._box.feed.rejected == 5)
    assert w.lane == "starting"


def test_a_picture_that_does_not_decode_is_black_and_counted(feeds):
    full = jpeg(96, 64)
    cut = full[:full.index(b"\xff\xda")]                     # the frame header is intact, the scan is missing
    assert mv.acceptable_picture(cut)
    f = feeds(still(cut))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    assert not rgb_of(c).any() and w.decode_errors == 1
    assert w.lane == "no_signal"                             # not shown as live
    w.draw(c, Rect(0, 0, 96, 64))
    assert w.decode_errors == 1                              # one count for one picture


def test_a_missing_decoder_is_black_and_counted_never_an_error(feeds, monkeypatch):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = make_canvas(96, 64)
    monkeypatch.setitem(sys.modules, "skia", None)           # `import skia` now fails
    w.draw(c, Rect(0, 0, 96, 64))
    assert not rgb_of(c).any() and w.decoder_missing and w.decode_errors == 1
    assert w.lane == "no_signal"


def test_the_widget_adds_no_dependency():
    src = open(mv.__file__).read()
    roots = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"numpy", "skia"}


# ---- feeds that behave badly -------------------------------------------------------------------------------------------------

def _endless_headers(h, srv, idx):
    head(h)
    h.wfile.write(b"--frame\r\n")
    while not srv.stop.is_set():
        h.wfile.write(b"X-Filler: 1\r\n")
        h.wfile.flush()


def _endless_blank_lines(h, srv, idx):
    head(h)
    while not srv.stop.is_set():
        h.wfile.write(b"\r\n" * 64)
        h.wfile.flush()


def _endless_line(h, srv, idx):
    head(h)
    h.wfile.write(b"--frame\r\nX-Long: ")
    while not srv.stop.is_set():
        h.wfile.write(b"a" * 4096)
        h.wfile.flush()


def _trickle(h, srv, idx):
    head(h)
    h.wfile.write(b"--frame\r\nContent-Length: 20000\r\n\r\n")
    while not srv.stop.is_set():
        h.wfile.write(b"\xff")
        h.wfile.flush()
        time.sleep(0.01)


def _stall_in_body(h, srv, idx):
    head(h)
    h.wfile.write(b"--frame\r\nContent-Length: 20000\r\n\r\n" + b"\xff" * 100)
    h.wfile.flush()
    srv.reached.set()
    hold(h, srv)


def _length(n):
    def behave(h, srv, idx):
        head(h)
        h.wfile.write(b"--frame\r\nContent-Length: %s\r\n\r\n" % n + jpeg()[:100])
        h.wfile.flush()
        hold(h, srv)
    return behave


def _empty_part_then_picture(h, srv, idx):
    head(h)
    h.wfile.write(b"--frame\r\nContent-Length: 0\r\n\r\n\r\n")
    part(h, jpeg())
    hold(h, srv)


def _no_length(h, srv, idx):
    head(h)
    h.wfile.write(b"--frame\r\n\r\n" + jpeg())
    h.wfile.flush()
    hold(h, srv)


def _other_delimiter(h, srv, idx):
    head(h)
    h.wfile.write(b"--elsewhere\r\nContent-Length: 10\r\n\r\n" + b"x" * 10)
    h.wfile.flush()
    hold(h, srv)


def _page(h, srv, idx):
    head(h, ctype="text/html; boundary=frame")                # the right body, under the wrong type
    part(h, jpeg())
    hold(h, srv, 1.0)


def _no_boundary(h, srv, idx):
    head(h, ctype="multipart/x-mixed-replace")
    part(h, jpeg())
    hold(h, srv, 1.0)


def _silent(h, srv, idx):
    head(h)
    hold(h, srv)


def _status(code, extra=()):
    """a perfectly good feed, but under another status"""
    def behave(h, srv, idx):
        head(h, status=code, extra=extra)
        part(h, jpeg())
        hold(h, srv, 1.0)
    return behave


@pytest.mark.parametrize("behave", [
    _endless_headers, _endless_blank_lines, _endless_line, _length(b"4294967296"), _length(b"-5"), _length(b"0"),
    _length(b"1e3"), _length(b"\xb2"), _length(b"262145"), _length(b"40001"), _no_length, _other_delimiter,
    _empty_part_then_picture,
])
def test_a_feed_that_breaks_a_size_limit_is_hung_up_on_at_once_and_nothing_is_shown(feeds, monkeypatch, behave):
    monkeypatch.setattr(mv, "PART_SECONDS", 60.0)             # the time limits are far away: only the size limit can cut
    monkeypatch.setattr(mv, "READ_SECONDS", 60.0)
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    f = feeds(behave)
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1)
    assert f.closed[0].wait(DEADLINE)
    assert f.wait_connections(2)                             # and it asks again
    assert w.lane == "starting" and w._slot.view().seq == 0
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    assert not rgb_of(c).any()
    assert w._box.feed.is_alive()


@pytest.mark.parametrize("behave", [_trickle, _stall_in_body, _silent])
def test_a_feed_that_is_too_slow_is_hung_up_on_and_nothing_is_shown(feeds, monkeypatch, behave):
    monkeypatch.setattr(mv, "PART_SECONDS", 0.3)
    monkeypatch.setattr(mv, "READ_SECONDS", 0.3)
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    f = feeds(behave)
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1) and f.closed[0].wait(DEADLINE)
    assert f.wait_connections(2)
    assert w.lane == "starting" and w._slot.view().seq == 0


@pytest.mark.parametrize("behave", [_page, _no_boundary, _status(404), _status(500), _status(204), _status(301),
                                    _status(302, [("Location", "http://192.0.2.7/x")]),
                                    lambda h, srv, i: h.wfile.write(b"garbage\r\n\r\n")])
def test_an_answer_that_is_not_a_feed_shows_nothing(feeds, monkeypatch, behave):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    f = feeds(behave)
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(3)
    assert w.lane == "starting" and w._slot.view().seq == 0


def test_a_missing_boundary_is_a_clean_refusal(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    f = feeds(_no_boundary)
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(3) and wait_for(lambda: w._box.feed.connections >= 3)
    assert w._box.feed.errors == 0 and w.lane == "starting"


def test_a_redirect_is_not_followed(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    elsewhere = feeds(still(jpeg()))
    f = feeds(_status(302, [("Location", elsewhere.url())]))
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(3)
    assert elsewhere.times == [] and w.lane == "starting"


def test_the_limit_is_the_variants_own_when_it_is_smaller(feeds):
    data = jpeg()
    f = feeds(still(data))
    w = feeds.widget(f, f.description(max_frame_bytes=len(data) - 1))
    assert f.wait_connections(1) and f.closed[0].wait(DEADLINE) and w.lane == "starting"
    f2 = feeds(still(data))
    w2 = feeds.widget(f2, f2.description(max_frame_bytes=len(data)))
    assert live(w2)


def test_a_part_may_be_split_in_pieces_and_a_chunked_answer_is_read(feeds):
    data = jpeg()

    def pieces(h, srv, idx):
        head(h)
        h.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(data))
        for i in range(0, len(data), 7):
            h.wfile.write(data[i:i + 7])
            h.wfile.flush()
        h.wfile.write(b"\r\n")
        hold(h, srv)

    f = feeds(pieces)
    w = feeds.widget(f, **LONG)
    assert live(w) and w._slot.view().jpeg == data


def test_a_boundary_in_quotes_and_with_dashes_is_understood(feeds):
    data = jpeg()

    def quoted(h, srv, idx):
        head(h, ctype='multipart/x-mixed-replace;boundary="--myframe"')
        h.wfile.write(b"--myframe\r\nContent-Length: %d\r\n\r\n" % len(data) + data + b"\r\n")
        h.wfile.flush()
        hold(h, srv)

    f = feeds(quoted)
    w = feeds.widget(f, **LONG)
    assert live(w)


# ---- reconnect, with pauses ----------------------------------------------------------------------------------------------------

class _Pauses:
    """Stands in for the feed's halt event.  Each call of wait() is one pause the feed schedules: the pause and the
    last error of the attempt before it are recorded.  By default no time passes (wait returns at once, as long as
    the feed is not stopped), so what is checked is the pause the widget asks for and never the speed of the
    machine; `real` passes the wait on to the real event.  After `stop_after` pauses the feed is stopped."""

    def __init__(self, inner, feed, waits, stop_after, real):
        self._inner, self._feed, self._waits, self._stop_after, self._real = inner, feed, waits, stop_after, real

    def wait(self, timeout=None):
        self._waits.append((timeout, self._feed.last_error))
        if self._stop_after is not None and len(self._waits) >= self._stop_after:
            self._inner.set()
        return self._inner.wait(timeout) if self._real else self._inner.is_set()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _record_pauses(monkeypatch, stop_after=None, real=False):
    """The list that fills with (pause, last error) for each pause of each feed started from now on."""
    real_session, waits = mv._Feed._session, []

    def session(self):
        if not isinstance(self._halt, _Pauses):
            self._halt = _Pauses(self._halt, self, waits, stop_after, real)
        return real_session(self)

    monkeypatch.setattr(mv._Feed, "_session", session)
    return waits


def test_reconnects_pause_longer_each_time_up_to_a_limit(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.04)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 0.16)
    waits = _record_pauses(monkeypatch, stop_after=6)
    f = feeds(lambda h, srv, i: head(h, status=503))
    feeds.widget(f, **LONG)
    assert wait_for(lambda: len(waits) >= 6), waits
    assert [pause for pause, _ in waits] == [0.04, 0.08, 0.16, 0.16, 0.16, 0.16]     # it grows, and stops at its limit


def test_the_pause_starts_over_after_a_connection_that_gave_a_picture(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 1.0)
    waits = _record_pauses(monkeypatch, stop_after=6)

    def behave(h, srv, idx):
        head(h)
        if idx == 3:
            part(h, jpeg())                                  # the fourth connection delivers, then ends

    f = feeds(behave)
    feeds.widget(f, **LONG)
    assert wait_for(lambda: len(waits) >= 6), waits
    assert [pause for pause, _ in waits] == [0.05, 0.1, 0.2, 0.05, 0.1, 0.2]       # starts over after the picture


def _reset(h) -> None:
    """End the connection with a real TCP reset (a close with a linger time of 0), not a clean end."""
    h.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    h.connection.close()


def test_the_pause_starts_over_after_a_connection_that_gave_pictures_and_was_reset(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 1.0)
    waits = _record_pauses(monkeypatch, stop_after=6)
    seen = {}

    def behave(h, srv, idx):
        head(h)
        part(h, jpeg())
        wait_for(lambda: "widget" in seen and seen["widget"]._slot.view().seq > idx)       # reset only after the feed has taken the picture
        _reset(h)

    f = feeds(behave)
    w = feeds.widget(f, **LONG)
    seen["widget"] = w
    assert wait_for(lambda: len(waits) >= 6), waits
    assert [pause for pause, _ in waits] == [0.05] * 6, waits                     # no pause grew: each connection gave a picture
    assert all(kind == "ConnectionResetError" for _, kind in waits), waits       # and each ended in a real reset
    assert w._box.feed.errors >= 6                                               # the reset is still counted as an error


def test_the_pause_grows_after_a_reset_before_any_picture(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.04)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 1.0)
    waits = _record_pauses(monkeypatch, stop_after=6)

    def behave(h, srv, idx):
        head(h)
        hold(h, srv, 0.05)                                  # the feed is waiting for a part when the reset comes
        _reset(h)

    f = feeds(behave)
    w = feeds.widget(f, **LONG)
    assert wait_for(lambda: len(waits) >= 6, 20.0), waits
    assert [pause for pause, _ in waits] == [0.04, 0.08, 0.16, 0.32, 0.64, 1.0]
    assert all(kind == "ConnectionResetError" for _, kind in waits), waits


# Every way a connection can end after it gave a picture: the pause still starts over, and the way it ended is
# still recorded.  Each connection gives one picture and then ends in the way named.

def _ends_clean(h, srv):
    pass                                                     # the server closes: end of file


def _ends_bad_length(h, srv):
    h.wfile.write(b"--frame\r\nContent-Length: 262145\r\n\r\n")
    h.wfile.flush()


def _ends_bad_delimiter(h, srv):
    h.wfile.write(b"not a delimiter\r\n")
    h.wfile.flush()


def _ends_stalled(h, srv):
    hold(h, srv)                                             # nothing more comes: the read runs out of time


def _incomplete_read(monkeypatch):
    """What http.client raises when a body ends short.  Its reads inside the feed's cannot do that (a chunked
    answer is refused first), so this one is put in by hand, in the place where a part is read."""
    real = mv._Feed._one_part

    def one_part(self, reader, boundary):
        reader.parts = getattr(reader, "parts", 0) + 1
        if reader.parts > 1:
            raise mv.http.client.IncompleteRead(b"")
        return real(self, reader, boundary)

    monkeypatch.setattr(mv._Feed, "_one_part", one_part)


def _cleanup_fails(monkeypatch):
    real = mv.http.client.HTTPConnection.close

    def close(self):
        real(self)
        self.closes = getattr(self, "closes", 0) + 1
        if self.closes > 1:                                  # the first close is http.client's own, in getresponse
            raise OSError("clean-up failed")

    monkeypatch.setattr(mv.http.client.HTTPConnection, "close", close)


@pytest.mark.parametrize("ending, prepare, error", [
    (lambda h, srv: _reset(h), None, "ConnectionResetError"),          # the real reset
    (_ends_clean, None, "cut: end"),                         # end of file
    (_ends_bad_length, None, "cut: length"),                 # a part that breaks a limit
    (_ends_bad_delimiter, None, "cut: delimiter"),
    (_ends_stalled, lambda m: _short_limits(m), "cut: time"),             # read timeout
    (lambda h, srv: hold(h, srv), _incomplete_read, "IncompleteRead"),      # an http.client error
    (_ends_clean, _cleanup_fails, "OSError"),               # an error in the clean-up of the session
], ids=["reset", "end-of-file", "part-length", "delimiter", "read-timeout", "http-client-error", "cleanup-error"])
def test_the_pause_starts_over_however_a_connection_ends_after_a_picture(feeds, monkeypatch, ending, prepare, error):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 1.0)
    if prepare is not None:
        prepare(monkeypatch)
    waits = _record_pauses(monkeypatch, stop_after=5)
    seen = {}

    def behave(h, srv, idx):
        head(h)
        part(h, jpeg())
        wait_for(lambda: "widget" in seen and seen["widget"]._slot.view().seq > idx)
        ending(h, srv)

    w = feeds.widget(feeds(behave), **LONG)
    seen["widget"] = w
    assert wait_for(lambda: len(waits) >= 5), waits
    assert [pause for pause, _ in waits] == [0.05] * 5, waits
    assert all(kind == error for _, kind in waits), waits
    assert w._slot.view().seq >= 5


@pytest.mark.parametrize("ending, error", [
    (lambda h, srv: None, "cut: end"),                       # the server closes: end of file
    (lambda h, srv: _reset(h), "ConnectionResetError"),      # the real reset
], ids=["close", "reset"])
def test_the_pause_starts_over_when_a_rejected_part_follows_a_picture(feeds, monkeypatch, ending, error):
    """A part that is no picture, after a picture on the same connection, does not take the picture back: the
    connection still gave an accepted picture, so the pause after it is the first pause again."""
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 1.0)
    waits = _record_pauses(monkeypatch, stop_after=5)
    seen = {}

    def behave(h, srv, idx):
        head(h)
        part(h, jpeg())
        wait_for(lambda: "widget" in seen and seen["widget"]._slot.view().seq > idx)       # the feed has taken the picture
        part(h, b"not a picture")
        wait_for(lambda: "widget" in seen and seen["widget"]._box.feed.rejected > idx)     # and has turned the next part away
        ending(h, srv)

    w = feeds.widget(feeds(behave), **LONG)
    seen["widget"] = w
    assert wait_for(lambda: len(waits) >= 5), waits
    assert [pause for pause, _ in waits] == [0.05] * 5, waits                     # no pause grew
    assert all(kind == error for _, kind in waits), waits
    assert w._slot.view().seq >= 5 and w._box.feed.rejected >= 5                 # each connection gave both parts


# One failed attempt after another must wait longer each time, whatever the attempt failed on: a kind of failure
# that started the pause over would ask its source four times a second for ever.

def _short_limits(monkeypatch, idle=0.1):
    monkeypatch.setattr(mv, "READ_SECONDS", idle)
    monkeypatch.setattr(mv, "PART_SECONDS", 0.1)
    monkeypatch.setattr(mv, "CONNECT_SECONDS", 0.5)


def _plain(behave, limits=False, idle=0.1):
    def make(feeds, monkeypatch):
        if limits:
            _short_limits(monkeypatch, idle)
        return feeds.widget(feeds(behave), **LONG)
    return make


def _refused_address(feeds, monkeypatch):
    monkeypatch.setattr(mv, "resolve_ipv4", Names([PUBLIC]))
    f = feeds(still(jpeg()))
    return feeds.widget(f, named(f), **LONG)


def _failing_resolver(feeds, monkeypatch):
    monkeypatch.setattr(mv, "resolve_ipv4", Names(OSError("no such name")))
    f = feeds(still(jpeg()))
    return feeds.widget(f, named(f), **LONG)


def _connect_refused(feeds, monkeypatch):
    f = feeds(lambda h, srv, i: None)
    description = f.description()
    f.close()                                                # the port now refuses connections
    return feeds.widget(f, description, **LONG)


def _rejected_then_end(h, srv, idx):
    head(h)
    part(h, b"not a picture")                                # a part that is no JPEG, then the end of the feed


def _end_after_head(h, srv, idx):
    head(h)


def _chunked_answer(h, srv, idx):
    head(h, extra=[("Transfer-Encoding", "chunked")])
    h.wfile.write(b"9\r\n--frame\r\n\r\n")
    hold(h, srv)


@pytest.mark.parametrize("make, error", [
    (_refused_address, "cut: address"),
    (_failing_resolver, "cut: resolve failed"),
    (_connect_refused, "ConnectionRefusedError"),
    (_plain(lambda h, srv, i: head(h, status=503)), ""),                       # wrong status
    (_plain(_page), ""),                                                      # wrong type
    (_plain(_no_boundary), ""),                                               # no boundary
    (_plain(lambda h, srv, i: hold(h, srv), limits=True, idle=60.0),
     "cut: head time"),                                                       # a head that runs out
    (_plain(_chunked_answer), "cut: chunked"),
    (_plain(_length(b"262145")), "cut: length"),                              # a part that breaks a limit ...
    (_plain(_endless_headers), "cut: headers"),                               # ... before any picture came
    (_plain(_stall_in_body, limits=True), "cut: time"),
    (_plain(_end_after_head), "cut: end"),
    (_plain(_rejected_then_end), "cut: end"),                                 # only parts that are no picture
], ids=["refused-address", "resolver-fails", "connect-refused", "status", "type", "boundary", "head-runs-out",
        "chunked", "part-size", "part-headers", "part-stalls", "end-after-head", "no-picture-then-end"])
def test_the_pause_grows_after_every_kind_of_failed_attempt(feeds, monkeypatch, make, error):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.04)
    monkeypatch.setattr(mv, "BACKOFF_MAX", 1.0)
    waits = _record_pauses(monkeypatch, stop_after=6)
    w = make(feeds, monkeypatch)
    assert wait_for(lambda: len(waits) >= 6, 20.0), waits
    pauses = [pause for pause, _ in waits]
    assert pauses == [0.04, 0.08, 0.16, 0.32, 0.64, 1.0]                      # each one longer than the one before, up to the limit
    assert all(kind == error for _, kind in waits), waits                     # and every attempt failed in this one way
    assert w.lane == "starting"


def test_an_unreachable_feed_keeps_trying_and_is_never_live(feeds, monkeypatch):
    f = feeds(lambda h, srv, i: None)
    port = f.port
    f.close()                                                # the port now refuses connections
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.01)
    w = MediaViewWidget("view", f"""{{"schema":"composeio.media/1","live":true,"updated_at":1,"variants":[{{"id":"r","codec":"jpeg","width":96,
        "height":64,"max_fps":30,"max_frame_bytes":40000,"transport":{{"kind":"http-mjpeg","url":"http://127.0.0.1:{port}/x"}}}}]}}""",
                        MediaViewOptions(**LONG))
    try:
        thread = w._box.feed
        assert wait_for(lambda: thread.errors >= 3)
        assert thread.is_alive() and w.lane == "starting" and thread.last_error
    finally:
        w.stop(2.0)


# ---- stop from every state, a dropped widget, two widgets ----------------------------------------------------------------------------

def test_stop_while_the_feed_stalls_in_a_read(feeds):
    f = feeds(_stall_in_body)
    w = feeds.widget(f, **LONG)
    assert f.reached.wait(DEADLINE)                          # the answer is on its way: the thread is reading the part
    t0 = time.monotonic()
    assert w.stop(5.0) is True
    assert time.monotonic() - t0 < 3.0                       # far below the read timeout of 10 s
    assert f.closed[0].wait(DEADLINE)


def test_stop_while_waiting_for_a_header(feeds):
    f = feeds(lambda h, srv, i: hold(h, srv))                # accepts, answers nothing
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1)
    assert w.stop(5.0) is True and f.closed[0].wait(DEADLINE)


def test_stop_during_the_pause_between_two_tries(feeds, monkeypatch):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 60.0)
    f = feeds(lambda h, srv, i: head(h, status=503))
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1)
    assert wait_for(lambda: w._box.feed.connections == 1)
    assert w.stop(5.0) is True                               # at once, not at the end of a pause of 60 s


def test_stop_while_connecting(monkeypatch):
    release = threading.Event()

    def stuck(ip, port, seconds):                   # a connect that does not come back (nothing can wake it)
        release.wait(DEADLINE)
        raise OSError("timed out")

    monkeypatch.setattr(mv, "_open_socket", stuck)
    w = MediaViewWidget("view", json.dumps(good()), MediaViewOptions(**LONG))
    thread = w._box.feed
    assert wait_for(lambda: thread.is_alive())
    t0 = time.monotonic()
    w.stop()                                        # does not wait for the thread
    assert time.monotonic() - t0 < 5.0              # (the connect would hold it for 10 s)
    assert thread.is_alive()                        # it ends when the connect gives up, not before
    release.set()
    thread.join(DEADLINE)
    assert not thread.is_alive()


def test_a_stop_between_connecting_and_asking_sends_no_request(feeds, monkeypatch):
    connected, go = threading.Event(), threading.Event()
    real = mv._open_socket

    def slow_connect(ip, port, seconds):
        sock = real(ip, port, seconds)
        connected.set()
        go.wait(DEADLINE)
        return sock

    monkeypatch.setattr(mv, "_open_socket", slow_connect)
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    thread = w._box.feed
    assert connected.wait(DEADLINE)
    w.stop()
    go.set()
    thread.join(DEADLINE)
    assert not thread.is_alive() and f.paths == []


def test_a_widget_that_is_dropped_without_stop_ends_its_thread(feeds):
    f = feeds(still(jpeg()))
    w = MediaViewWidget("view", f.description(), MediaViewOptions(**LONG))     # nothing else holds it
    thread = w._box.feed
    assert live(w)
    del w
    gc.collect()
    thread.join(DEADLINE)
    assert not thread.is_alive()
    assert f.closed[0].wait(DEADLINE)


def test_two_widgets_on_one_feed_do_not_disturb_each_other(feeds):
    n = [0]

    def steady(h, srv, idx):
        head(h)
        while not srv.stop.is_set():
            n[0] += 1
            part(h, jpeg(32, 24, n[0] & 255))
            time.sleep(0.005)

    f = feeds(steady)
    a = feeds.widget(f, **LONG)
    b = feeds.widget(f, **LONG)
    assert live(a) and live(b)
    assert f.wait_connections(2) and len(f.times) == 2       # one connection each: nothing is shared
    seq = b._slot.view().seq
    assert a.stop(DEADLINE) is True
    assert wait_for(lambda: b._slot.view().seq > seq + 3)    # the other keeps receiving
    assert b.lane == "live"
    c = make_canvas(32, 24)
    b.draw(c, Rect(0, 0, 32, 24))
    assert rgb_of(c).any()


# ---- where a description may send the display (a bus value must never lead out of the home network) -------------------

PUBLIC = dotted(203, 0, 113, 9)

ALLOWED_EDGES = [(127, 0, 0, 0), (127, 255, 255, 255), (127, 0, 0, 1), (10, 0, 0, 0), (10, 255, 255, 255),
                 (172, 16, 0, 0), (172, 31, 255, 255), (172, 20, 1, 1), (192, 168, 0, 0), (192, 168, 255, 255),
                 (169, 254, 0, 0), (169, 254, 255, 255)]
JUST_OUTSIDE = [(126, 255, 255, 255), (128, 0, 0, 0), (9, 255, 255, 255), (11, 0, 0, 0), (172, 15, 255, 255),
                (172, 32, 0, 0), (192, 167, 255, 255), (192, 169, 0, 0), (169, 253, 255, 255), (169, 255, 0, 0),
                (100, 64, 0, 1), (192, 0, 2, 1), (203, 0, 113, 9), (8, 8, 8, 8), (1, 1, 1, 1)]
NEVER = [(0, 0, 0, 0), (255, 255, 255, 255), (224, 0, 0, 1), (239, 255, 255, 255), (240, 0, 0, 1),
         (0, 0, 0, 1), (127 + 128, 0, 0, 1)]
OTHER_FORMS = ["2130706433", "0x7f.0.0.1", "0177.0.0.1", "127.1", "127.0.1", "0x7f000001", "17700000001",
               "127.0.0.01", "127.000.000.001", "127.0.0.1.", ".127.0.0.1", "127.0.0.256", "127.0.0.-1",
               "\uff11\uff12\uff17.0.0.1", "127\u30020.0.1", "[::1]", "[::ffff:7f00:1]", "localhost", "cam", "127.0.0.1.local.example"]


def via_variant(host):
    return choose_variant(described(variant("v", url=f"http://{host}/f")))[0]


@pytest.mark.parametrize("octets", ALLOWED_EDGES)
def test_each_range_is_allowed_at_both_edges(octets):
    ip = dotted(*octets)
    assert mv.address_allowed(ip) is True
    assert via_variant(ip) == "ok"


@pytest.mark.parametrize("octets", JUST_OUTSIDE + NEVER)
def test_addresses_just_outside_the_ranges_and_the_never_addresses_are_refused(octets):
    ip = dotted(*octets)
    assert mv.address_allowed(ip) is False
    assert via_variant(ip) == "unsupported"


@pytest.mark.parametrize("host", OTHER_FORMS)
def test_other_ways_of_writing_an_address_are_refused(host):
    assert mv.address_allowed(host) is False
    assert via_variant(host) == "unsupported"


def test_address_allowed_takes_only_text():
    for odd in (None, 5, 2130706433, b"127.0.0.1", ["127.0.0.1"], "127.0.0.1\n", " 127.0.0.1", ""):
        assert mv.address_allowed(odd) is False


def test_the_rule_for_several_answers_is_the_first_if_all_are_allowed_else_none():
    assert mv.pick_address([LAN, LAN2]) == LAN
    assert mv.pick_address([LAN2, LAN]) == LAN2
    assert mv.pick_address([LAN]) == LAN
    assert mv.pick_address([LAN, PUBLIC]) is None          # one public answer refuses them all, in either order
    assert mv.pick_address([PUBLIC, LAN]) is None
    assert mv.pick_address([LAN, dotted(0, 0, 0, 0)]) is None
    assert mv.pick_address([]) is None
    assert mv.pick_address(iter([LAN])) == LAN


def test_a_public_numeric_address_is_never_connected_to_even_when_it_gets_past_the_description(monkeypatch):
    log = []
    monkeypatch.setattr(mv, "_open_socket", lambda *a: log.append(a))
    feed = mv._Feed(mv._Target(PUBLIC, 80, "/f", 1000), mv._Newest(time.monotonic))
    with pytest.raises(mv._Cut):
        feed._session()
    assert log == []


@pytest.fixture
def opens(monkeypatch):
    """Every connection the feed opens: (address, port).  The real connect still happens."""
    real, log = mv._open_socket, []

    def spy(ip, port, seconds):
        log.append((ip, port))
        return real(ip, port, seconds)

    monkeypatch.setattr(mv, "_open_socket", spy)
    return log


@pytest.fixture
def dns(monkeypatch):
    """Every call to the system's resolver that is not the feed's own, by thread name: the feed must make none."""
    log = []
    real_info, real_name = socket.getaddrinfo, socket.gethostbyname

    def info(*a, **k):
        log.append((threading.current_thread().name, a[0]))
        return real_info(*a, **k)

    def name(host):
        log.append((threading.current_thread().name, host))
        return real_name(host)

    monkeypatch.setattr(socket, "getaddrinfo", info)
    monkeypatch.setattr(socket, "gethostbyname", name)
    return log


class Names:
    """A resolver of the test's own: answers are served in order (the last one repeats); an Exception is raised."""

    def __init__(self, *script):
        self.script, self.calls, self.served = list(script), [], []

    def __call__(self, host, port):
        self.calls.append((host, port))
        answer = self.script[min(len(self.calls), len(self.script)) - 1]
        self.served.append(answer)
        if isinstance(answer, Exception):
            raise answer
        return list(answer)


def named(f, name="cam-one.local"):
    return f.description(url=f"http://{name}:{f.port}/feeds/example.mjpeg")


def one_picture_then_end(h, srv, idx):
    head(h)
    part(h, jpeg())


def test_a_local_name_is_resolved_once_connected_by_that_address_and_asked_for_by_name(feeds, monkeypatch, opens, dns):
    names = Names(["127.0.0.1"])
    monkeypatch.setattr(mv, "resolve_ipv4", names)
    f = feeds(still(jpeg()))
    w = feeds.widget(f, named(f), **LONG)
    assert live(w)
    assert names.calls == [("cam-one.local", f.port)]                  # one resolution for the one attempt
    assert opens == [("127.0.0.1", f.port)]                            # the connection went to that very address
    assert f.hosts == [f"cam-one.local:{f.port}"]                      # and the request names the host
    assert [n for n in dns if n[0].startswith("media_view")] == []     # nothing else resolved anything


def test_a_name_that_answers_differently_the_second_time_cannot_redirect_the_connection(feeds, monkeypatch, opens, dns):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    names = Names(["127.0.0.1"], [PUBLIC], ["127.0.0.1"], [PUBLIC], ["127.0.0.1"])
    monkeypatch.setattr(mv, "resolve_ipv4", names)
    f = feeds(one_picture_then_end)
    w = feeds.widget(f, named(f), **LONG)
    thread = w._box.feed
    assert wait_for(lambda: len(names.calls) >= 6)
    w.stop(DEADLINE)
    thread.join(DEADLINE)
    assert {ip for ip, _ in opens} == {"127.0.0.1"} and PUBLIC not in [ip for ip, _ in opens]
    allowed = [a for a in names.served if a == ["127.0.0.1"]]
    assert 0 <= len(allowed) - len(opens) <= 1 and len(f.times) <= len(opens)   # one connection for each good answer
    # (the last answer may have come as stop did: then it is not used), and none for a public one
    assert [n for n in dns if n[0].startswith("media_view")] == []


@pytest.mark.parametrize("answers", [[PUBLIC], ["127.0.0.1", PUBLIC], [PUBLIC, "127.0.0.1"], [], [dotted(0, 0, 0, 0)],
                                     [dotted(224, 0, 0, 251)], [dotted(255, 255, 255, 255)]])
def test_a_local_name_with_one_answer_outside_the_ranges_is_refused_whole(feeds, monkeypatch, opens, answers):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    names = Names(answers)
    monkeypatch.setattr(mv, "resolve_ipv4", names)
    f = feeds(still(jpeg()))
    w = feeds.widget(f, named(f), **LONG)
    thread = w._box.feed
    assert wait_for(lambda: len(names.calls) >= 3)                       # it keeps asking, and keeps refusing
    assert opens == [] and f.times == [] and w.lane == "starting" and thread.last_error == "cut: address"


def test_a_resolver_that_fails_is_a_failed_attempt(feeds, monkeypatch, opens):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    names = Names(OSError("no such name"))
    monkeypatch.setattr(mv, "resolve_ipv4", names)
    f = feeds(still(jpeg()))
    w = feeds.widget(f, named(f), **LONG)
    assert wait_for(lambda: len(names.calls) >= 3)
    assert opens == [] and w.lane == "starting" and w._box.feed.last_error == "cut: resolve failed"


def test_with_several_allowed_answers_the_first_one_is_taken(feeds, monkeypatch, opens):
    names = Names(["127.0.0.1", "127.0.0.2", LAN])
    monkeypatch.setattr(mv, "resolve_ipv4", names)
    f = feeds(still(jpeg()))
    w = feeds.widget(f, named(f), **LONG)
    assert live(w)
    assert opens == [("127.0.0.1", f.port)]


def test_the_system_resolver_is_asked_for_ipv4_and_ipv6_answers_are_ignored(monkeypatch):
    seen = []
    v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 80, 0, 0))
    v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))
    v4b = (socket.AF_INET, socket.SOCK_STREAM, 6, "", (LAN, 80))

    def info(host, port, family=0, type=0, *a, **k):
        seen.append((host, port, family, type))
        return [v6, v4, v6, v4b]

    monkeypatch.setattr(socket, "getaddrinfo", info)
    assert mv.resolve_ipv4("cam.local", 80) == ["127.0.0.1", LAN]
    assert seen == [("cam.local", 80, socket.AF_INET, socket.SOCK_STREAM)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [v6])
    assert mv.resolve_ipv4("cam.local", 80) == []                       # only IPv6: nothing, so the attempt is refused
    assert mv.pick_address(mv.resolve_ipv4("cam.local", 80)) is None


def test_the_connected_peer_is_checked_against_the_address_chosen(feeds, monkeypatch):
    real = mv._open_socket

    class Liar:
        def __init__(self, sock, peer):
            self._sock, self._peer = sock, peer

        def getpeername(self):
            return (self._peer, 80)

        def __getattr__(self, name):
            return getattr(self._sock, name)

    for peer in (PUBLIC, LAN2, "127.0.0.2"):
        monkeypatch.setattr(mv, "_open_socket", lambda ip, port, secs, peer=peer: Liar(real(ip, port, secs), peer))
        f = feeds(still(jpeg()))
        feed = mv._Feed(mv._Target("127.0.0.1", f.port, "/f", 40000), mv._Newest(time.monotonic))
        with pytest.raises(mv._Cut, match="peer"):
            feed._session()
        assert f.paths == []                                             # no request was sent


def test_proxy_settings_of_the_environment_are_not_used(feeds, monkeypatch):
    proxy = feeds(lambda h, srv, i: head(h, status=502))
    for key in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(key, f"http://127.0.0.1:{proxy.port}")
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    assert proxy.times == [] and len(f.times) == 1
    names = {a.module if isinstance(a, ast.ImportFrom) else n.name
             for a in ast.walk(ast.parse(inspect.getsource(mv))) if isinstance(a, (ast.Import, ast.ImportFrom))
             for n in getattr(a, "names", [])} | {a.module for a in ast.walk(ast.parse(inspect.getsource(mv)))
                                                  if isinstance(a, ast.ImportFrom)}
    assert not any(str(n).startswith(("urllib", "requests", "httpx")) for n in names)


# ---- the resolution has a time limit, and stop is not held up by it ----------------------------------------------------

def resolver_threads():
    return {t for t in threading.enumerate() if t.name == "media_view-resolve" and t.is_alive()}


def test_a_resolution_that_takes_too_long_is_a_failed_attempt_and_they_do_not_pile_up(feeds, monkeypatch, opens):
    monkeypatch.setattr(mv, "RESOLVE_SECONDS", 0.15)
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.02)
    waits = _record_pauses(monkeypatch, real=True)
    gate, calls = threading.Event(), []

    def slow_then_fast(host, port):
        calls.append(host)
        if len(calls) == 1:
            gate.wait(DEADLINE)                              # the first one does not come back
        return ["127.0.0.1"]

    monkeypatch.setattr(mv, "resolve_ipv4", slow_then_fast)
    before = resolver_threads()
    f = feeds(still(jpeg()))
    w = feeds.widget(f, named(f), **LONG)
    assert wait_for(lambda: len(waits) >= 5)                 # five failed attempts (each is followed by a pause)
    kinds = [kind for _, kind in waits[:5]]
    assert kinds == ["cut: resolve time"] + ["cut: resolver busy"] * 4, kinds
    assert len(calls) == 1 and len(resolver_threads() - before) == 1 and opens == []     # many attempts, still one resolver call
    gate.set()                                               # it comes back (its answer is of no use to the old attempt)
    assert live(w)                                           # the next attempt resolves again and connects
    assert len(calls) == 2 and opens == [("127.0.0.1", f.port)]


def test_stop_is_not_held_up_by_a_resolution_and_the_thread_ends_when_it_returns(feeds, monkeypatch):
    monkeypatch.setattr(mv, "RESOLVE_SECONDS", 30.0)
    gate, started = threading.Event(), threading.Event()

    def stuck(host, port):
        started.set()
        gate.wait(DEADLINE)
        return ["127.0.0.1"]

    monkeypatch.setattr(mv, "resolve_ipv4", stuck)
    before = resolver_threads()
    f = feeds(still(jpeg()))
    w = feeds.widget(f, named(f), **LONG)
    thread = w._box.feed
    assert started.wait(DEADLINE)
    t0 = time.monotonic()
    w.stop()
    assert time.monotonic() - t0 < 5.0                       # stop does not wait (the resolver call holds for 10 s)
    thread.join(2.0)
    assert not thread.is_alive()                             # the feed thread is gone at once, not after 30 s
    assert len(resolver_threads() - before) == 1             # the resolver call cannot be interrupted: its thread runs on
    assert all(t.daemon for t in resolver_threads() - before)  # and never keeps the process from ending
    gate.set()
    assert wait_for(lambda: not (resolver_threads() - before))   # and ends when the call returns
    assert f.times == []                                     # the late answer connected to nothing


def test_stop_before_the_resolution_starts_resolves_nothing(monkeypatch):
    names = Names(["127.0.0.1"])
    monkeypatch.setattr(mv, "resolve_ipv4", names)
    feed = mv._Feed(mv._Target("cam.local", 80, "/f", 1000), mv._Newest(time.monotonic))
    feed.stop()
    with pytest.raises(mv._Cut):
        feed._address()
    assert names.calls == []


# ---- a change of the description ----------------------------------------------------------------------------------------

def test_every_key_of_the_variant_counts_for_the_same_description(monkeypatch):
    monkeypatch.setattr(mv, "_open_socket", lambda *a: (_ for _ in ()).throw(OSError("no network in this test")))
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 30.0)
    base = dict(width=96, height=64, max_frame_bytes=40000, url=f"http://{LAN}/a")
    w = MediaViewWidget("v", described(variant("a", **base)))
    try:
        first = w._box.feed
        assert w.on_descriptor(described(variant("a", **base))) == "same" and w._box.feed is first
        changes = [dict(vid="b"), dict(width=100), dict(height=70), dict(max_frame_bytes=30000),
                   dict(url=f"http://{LAN2}/a"), dict(url=f"http://{LAN}:8080/a"), dict(url=f"http://{LAN}/other")]
        for change in changes:
            keep = w._box.feed
            args = dict(base, vid="a")
            args.update(change)
            vid = args.pop("vid")
            assert w.on_descriptor(described(variant(vid, **args))) == "ok", change
            assert w._box.feed is not keep, change             # a new feed
            assert wait_for(lambda: not keep.is_alive()), change
            assert w.on_descriptor(described(variant(vid, **args))) == "same", change
            base = dict(base, **{k: v for k, v in args.items() if k in base})
    finally:
        w.stop(2.0)


def test_a_change_of_only_the_frame_limit_restarts_the_feed_and_forgets_the_picture(feeds):
    data = jpeg()
    f = feeds(still(data))
    w = feeds.widget(f, f.description(max_frame_bytes=len(data) + 10), **LONG)
    assert live(w)
    old = w._box.feed
    assert w.on_descriptor(f.description(max_frame_bytes=len(data) - 1)) == "ok"
    assert w.lane == "starting" and w._box.feed is not old           # the picture is gone at once
    assert wait_for(lambda: not old.is_alive())
    assert f.wait_connections(2) and f.closed[1].wait(DEADLINE)      # the picture over the new limit: hung up on
    assert w.lane == "starting"                                      # and never shown
    assert w.on_descriptor(f.description(max_frame_bytes=len(data))) == "ok" and live(w)    # exactly the limit passes


# ---- draw: a rectangle far outside, NaN, infinity, and the caller's paint ------------------------------------------------

class Spy(SkiaCanvas):
    def __init__(self):
        super().__init__()
        self.blits = []

    def blit_rows(self, x, y, rows):
        ok = super().blit_rows(x, y, rows)
        self.blits.append((x, y, rows.w, rows.h, ok))
        return ok


def spy_canvas(w=120, h=80):
    c = Spy()
    c.create_surface(w, h)
    c.set_fill_color(0, 0, 0, 255)
    c.fill_rect(0, 0, w, h)
    return c


NAN, INF = float("nan"), float("inf")
FAR = [Rect(1e9, 0, 96, 64), Rect(0, 1e9, 96, 64), Rect(-1e9, -1e9, 96, 64), Rect(40000, 0, 96, 64),
       Rect(-40000, 0, 96, 64), Rect(0, 40000, 96, 64), Rect(0, -40000, 96, 64), Rect(32767, 0, 96, 64),
       Rect(-32767 - 96, 0, 96, 64), Rect(-33000, -33000, 90000, 90000), Rect(0, 0, 90000, 90000),
       Rect(1e18, 1e18, 1e18, 1e18), Rect(-1e18, -1e18, 1e18, 1e18), Rect(2.0 ** 70, 0, 96, 64),
       Rect(NAN, 0, 96, 64), Rect(0, NAN, 96, 64), Rect(0, 0, NAN, 64), Rect(0, 0, 96, NAN),
       Rect(INF, 0, 96, 64), Rect(-INF, 0, 96, 64), Rect(0, 0, INF, INF), Rect(0, 0, -INF, 64),
       Rect(NAN, NAN, NAN, NAN), Rect(INF, INF, INF, INF), Rect(0, 0, 90000, 40), Rect(0, 0, 40, 90000),
       Rect(-40000, 0, 80000, 40), Rect(0, -40000, 40, 80000), Rect(-2 ** 58, 0, 2 ** 58 + 40, 40),
       Rect(0, -2 ** 58, 40, 2 ** 58 + 40), Rect(-2 ** 58, -2 ** 58, 2 ** 58 + 40, 2 ** 58 + 40)]


@pytest.mark.parametrize("fit", ["contain", "cover"])
def test_a_rectangle_far_outside_or_with_nan_or_infinity_never_raises_and_blit_rows_only_gets_good_positions(feeds, fit):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, fit=fit, **LONG)
    assert live(w)
    for rect in FAR:
        c = spy_canvas()
        w.draw(c, rect)                                              # may not raise
        for x, y, bw, bh, ok in c.blits:
            assert ok is True and -32767 <= x <= 32767 and -32767 <= y <= 32767 and 0 < bw <= 32767 and 0 < bh <= 32767, rect
    c = spy_canvas()
    w.draw(c, Rect(NAN, 0, 96, 64))
    assert c.blits == []                                             # nothing to draw into


def test_a_rectangle_with_a_side_beyond_the_limit_gets_black_only_so_the_scaling_stays_exact(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, fit="cover", **LONG)
    assert live(w)
    for rect in (Rect(0, 0, mv.MAX_RECT + 1, 40), Rect(0, 0, 40, mv.MAX_RECT + 1), Rect(-mv.MAX_RECT - 1, 0, 40, 40),
                 Rect(0, -mv.MAX_RECT - 1, 40, 40), Rect(2 ** 58, 0, 40, 40)):
        c = spy_canvas()
        w.draw(c, rect)
        assert c.blits == [], rect
    c = spy_canvas()
    w.draw(c, Rect(0, 0, mv.MAX_RECT, 40))                           # the limit itself is still a rectangle
    assert c.blits


def test_a_rectangle_that_reaches_the_canvas_from_far_outside_still_draws_what_it_can(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, fit="cover", **LONG)
    assert live(w)
    c = spy_canvas(40, 40)
    w.draw(c, Rect(-20000, 0, 20040, 40))                           # its right end is on the 40 x 40 canvas
    assert c.blits and all(ok for *_, ok in c.blits) and rgb_of(c).any()


def paint_of(c):
    return (c._fill_paint.getColor(), c._shadow, c._gradient_paint, c._canvas.getSaveCount())


class KeepsPaint(SkiaCanvas):
    """A canvas whose save() and restore() cover the paint, as the drawing contract says they do."""

    def __init__(self):
        super().__init__()
        self.kept = []

    def save(self):
        self.kept.append((skia.Paint(self._fill_paint), self._shadow, self._gradient_paint))
        super().save()

    def restore(self):
        super().restore()
        if self.kept:
            self._fill_paint, self._shadow, self._gradient_paint = self.kept.pop()


def test_on_a_canvas_that_keeps_the_paint_the_widget_leaves_the_callers_paint(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = KeepsPaint()
    c.create_surface(120, 80)
    c.set_fill_color(10, 20, 30, 255)
    c.set_shadow(2, 2, 3, (200, 100, 50, 255))
    before = paint_of(c)
    w.draw(c, Rect(5, 5, 96, 64))
    assert paint_of(c) == before
    assert c._canvas.getSaveCount() == before[3]
    c.set_linear_gradient(0, 0, 10, 10, [GradientStop(0.0, 255, 0, 0), GradientStop(1.0, 0, 0, 255)])
    gradient = c._gradient_paint
    w.draw(c, Rect(5, 5, 96, 64))
    assert c._gradient_paint is gradient


def test_on_the_skia_canvas_the_widgets_own_black_ground_stays_and_the_picture_leaves_nothing(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = Spy()
    c.create_surface(120, 80)
    c.set_fill_color(10, 20, 30, 255)
    c.set_shadow(2, 2, 3, (200, 100, 50, 255))
    c.set_linear_gradient(0, 0, 10, 10, [GradientStop(0.0, 255, 0, 0), GradientStop(1.0, 0, 0, 255)])
    w.draw(c, Rect(5, 5, 96, 64))
    assert c.blits and all(ok for *_, ok in c.blits) and rgb_of(c).any()      # the picture was drawn
    assert c._fill_paint.getColor() == skia.ColorSetARGB(255, 0, 0, 0)       # the black ground's, not the last run's
    assert c._shadow is None and c._gradient_paint is None                  # as the module text says
    assert c._canvas.getSaveCount() == 1                                   # but the save stack is as it was
    text = inspect.getsource(mv)
    assert "cover neither" not in text and "black ground" in text and "keeps the paint it finds" in text
    assert "last run" not in text


def test_the_picture_leaves_the_skia_canvas_paint_as_the_black_ground_set_it_also_with_a_noisy_last_run(feeds):
    class Last(Spy):
        def blit_rows(self, x, y, rows):
            ok = super().blit_rows(x, y, rows)
            self.after_blit = self._fill_paint.getColor()
            return ok

    f = feeds(still(jpeg(n=170)))
    w = feeds.widget(f, **LONG)
    assert live(w)
    c = Last()
    c.create_surface(120, 80)
    c.set_fill_color(200, 10, 10, 255)
    w.draw(c, Rect(5, 5, 96, 64))
    assert c.after_blit == skia.ColorSetARGB(255, 0, 0, 0)


class IntsOnly(SkiaCanvas):
    """records the exact types of what the widget hands to blit_rows"""

    def __init__(self):
        super().__init__()
        self.types = []

    def blit_rows(self, x, y, rows):
        self.types.append((type(x), type(y), type(rows.w), type(rows.h)))
        return super().blit_rows(x, y, rows)


NUMPY_RECTS = [Rect(np.int64(5), np.int64(5), np.int64(96), np.int64(64)),
               Rect(np.int32(5), np.int32(5), np.int32(96), np.int32(64)),
               Rect(np.uint8(5), np.uint8(5), np.uint8(96), np.uint8(64)),
               Rect(np.float32(5.5), np.float32(5.5), np.float32(96.5), np.float32(64.5)),
               Rect(np.float64(5.5), np.float64(5.5), np.float64(96.5), np.float64(64.5)),
               Rect(np.int64(-3), np.int64(-3), np.int64(96), np.int64(64))]


@pytest.mark.parametrize("fit", ["contain", "cover"])
@pytest.mark.parametrize("rect", NUMPY_RECTS)
def test_the_widget_hands_blit_rows_plain_ints_also_for_a_rectangle_of_numpy_numbers(feeds, rect, fit):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, fit=fit, **LONG)
    assert live(w)
    c = IntsOnly()
    c.create_surface(120, 80)
    w.draw(c, rect)
    assert c.types and all(t == (int, int, int, int) for t in c.types)
    assert rgb_of(c).any()                                           # and the picture shows


def test_a_numpy_integer_is_an_int_for_the_position_but_not_for_the_size_of_a_picture():
    from composeio.render.canvas import PIXEL_RGB565BE, ROWS_BAD, ROWS_OK, PixelRows, check_pixel_rows
    c = make_canvas(20, 20)
    data = bytes(2 * 4 * 4)
    assert c.blit_rows(np.int64(1), np.int32(2), PixelRows(4, 4, PIXEL_RGB565BE, data)) is True
    assert check_pixel_rows(PixelRows(4, 4, PIXEL_RGB565BE, data))[0] == ROWS_OK
    assert check_pixel_rows(PixelRows(np.int64(4), 4, PIXEL_RGB565BE, data))[0] == ROWS_BAD


def test_the_callers_shadow_is_not_cast_by_the_black_ground(feeds):
    w = MediaViewWidget("v", None)                                   # no picture: only the black ground
    c = SkiaCanvas()
    c.create_surface(60, 60)
    c.set_fill_color(0, 0, 0, 255)
    c.fill_rect(0, 0, 60, 60)
    c.set_shadow(10, 10, 0, (255, 255, 255, 255))
    w.draw(c, Rect(5, 5, 20, 20))
    assert not rgb_of(c).any()                                       # no white shadow anywhere


# ---- the constructor ----------------------------------------------------------------------------------------------------------------------

def test_the_age_of_a_picture_is_measured_by_a_clock_that_does_not_step():
    assert MediaViewOptions().clock is time.monotonic


def test_the_constructor_takes_the_data_by_position_and_the_settings_as_one_frozen_value():
    params = list(inspect.signature(MediaViewWidget.__init__).parameters)
    assert params == ["self", "widget_id", "descriptor", "options"] and len(params) <= 5
    o = MediaViewOptions()
    with pytest.raises(FrozenInstanceError):
        o.fit = "cover"
    assert (o.fit, o.no_signal_after_ms, o.width, o.height) == ("contain", 2000, 360, 360)
    w = MediaViewWidget("v", None)
    assert (w.fit, w.no_signal_after_ms, w.widget_type, w.widget_id) == ("contain", 2000, "media_view", "v")
    assert w.lane == "no_bus" and w._box.feed is None
    for bad, fit, ms in ((MediaViewOptions(fit="stretch", no_signal_after_ms=0), "contain", 2000),
                         (MediaViewOptions(fit="cover", no_signal_after_ms=-5), "cover", 2000),
                         (MediaViewOptions(no_signal_after_ms=float("nan")), "contain", 2000),
                         (MediaViewOptions(no_signal_after_ms=True), "contain", 2000),
                         (MediaViewOptions(no_signal_after_ms="9"), "contain", 2000),
                         (MediaViewOptions(no_signal_after_ms=750.9), "contain", 750)):
        x = MediaViewWidget("v", None, bad)
        assert (x.fit, x.no_signal_after_ms) == (fit, ms)
    x = MediaViewWidget("v", None, MediaViewOptions(width=float("inf"), height=-1))
    assert x.measure(Constraints(1000, 1000)) == type(x.measure(Constraints(1, 1)))(360, 360)


def test_the_widget_is_not_registered_with_the_scene_parser():
    from composeio.render.engine import parser
    text = open(parser.__file__).read()
    assert "media_view" not in text


# ---- the answer's head has a total time limit ------------------------------------------------------------------------------

def head_timers():
    return [t for t in threading.enumerate() if t.name == "media_view-head" and t.is_alive()]


def _trickle_head(h, srv, idx):
    """The status line and a header that never ends: one byte every 0.2 s, never a blank line."""
    h.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
    while not srv.stop.is_set():
        h.wfile.write(b"a")
        h.wfile.flush()
        time.sleep(0.2)


def _silent_head(h, srv, idx):
    hold(h, srv)                                             # reads the request, answers nothing


@pytest.mark.parametrize("behave", [_trickle_head, _silent_head])
def test_a_source_that_trickles_or_withholds_its_http_head_is_cut_in_total_and_asked_again(feeds, monkeypatch, behave):
    """Each byte of the trickle is inside the idle limit (0.5 s), so only a limit on the whole head can cut it."""
    monkeypatch.setattr(mv, "READ_SECONDS", 0.5 if behave is _trickle_head else 60.0)
    monkeypatch.setattr(mv, "PART_SECONDS", 0.5)
    monkeypatch.setattr(mv, "CONNECT_SECONDS", 0.5)
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    f = feeds(behave)
    t0 = time.monotonic()
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1)
    assert f.closed[0].wait(8.0), "the feed kept the head open for more than 16 times the limit"
    assert time.monotonic() - t0 < 6.0                       # (without a total limit the trickle never ends)
    assert f.wait_connections(2)                             # and it asks again
    feed = w._box.feed
    assert wait_for(lambda: feed.last_error == "cut: head time")
    assert feed.errors == 0 and w.lane == "starting"
    stopped = time.monotonic()
    assert w.stop(5.0) is True and time.monotonic() - stopped < 5.0       # stop still ends it at once
    assert wait_for(lambda: head_timers() == [])


def test_a_head_that_comes_in_time_is_not_cut_later_and_leaves_no_timer(feeds, monkeypatch):
    monkeypatch.setattr(mv, "PART_SECONDS", 1.5)
    monkeypatch.setattr(mv, "READ_SECONDS", 5.0)

    def late_head(h, srv, idx):                              # the head at 0.1 s, parts for longer than the limit
        time.sleep(0.1)
        head(h)
        while not srv.stop.is_set():
            part(h, jpeg())
            time.sleep(0.05)

    f = feeds(late_head)
    w = feeds.widget(f, **LONG)
    assert live(w)
    assert head_timers() == []                               # gone as soon as the head came, not at the end of the feed
    time.sleep(1.7)                                          # past the limit (a wait for the absence of a cut)
    assert len(f.times) == 1 and not f.closed[0].is_set() and w.lane == "live"


def test_the_timer_ends_with_stop_during_the_head_with_a_dropped_widget_and_after_a_cut(feeds, monkeypatch):
    monkeypatch.setattr(mv, "PART_SECONDS", 60.0)
    monkeypatch.setattr(mv, "READ_SECONDS", 60.0)
    f = feeds(_silent_head)
    w = feeds.widget(f, **LONG)
    assert wait_for(lambda: len(head_timers()) == 1)         # the feed waits for the head, under its timer
    assert w.stop(3.0) is True
    assert wait_for(lambda: head_timers() == [])
    dropped = MediaViewWidget("view", f.description(), MediaViewOptions(**LONG))
    assert wait_for(lambda: len(head_timers()) == 1)
    thread = dropped._box.feed
    del dropped
    gc.collect()
    thread.join(DEADLINE)
    assert not thread.is_alive()
    assert wait_for(lambda: head_timers() == [])


class _SpySocket:
    def __init__(self):
        self.shutdowns = []

    def shutdown(self, how):
        self.shutdowns.append(how)


def test_the_head_timer_hangs_up_its_own_socket_once_and_never_after_it_is_over():
    late = _SpySocket()
    with mv._HeadDeadline(late, 0.05) as d:
        assert wait_for(lambda: d.expired, 3.0)
    assert late.shutdowns == [socket.SHUT_RDWR] and d.expired
    prompt = _SpySocket()
    with mv._HeadDeadline(prompt, 0.5) as d:
        pass                                                 # the head came at once
    time.sleep(0.8)                                          # past the limit: it must not fire
    assert prompt.shutdowns == [] and not d.expired
    d._fire()                                                # a fire that was already on its way when the head came
    assert prompt.shutdowns == [] and not d.expired
    assert head_timers() == []


def test_a_connect_has_its_own_time_limit_and_a_failed_one_is_one_failed_attempt(monkeypatch):
    made = []

    class Fake:
        def __init__(self, *a):
            self.timeouts, self.address, self.closed = [], None, False
            made.append(self)

        def settimeout(self, seconds):
            self.timeouts.append(seconds)

        def connect(self, address):
            self.address = address
            raise TimeoutError("timed out")

        def close(self):
            self.closed = True

    monkeypatch.setattr(mv, "socket", types.SimpleNamespace(
        socket=Fake, AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, SHUT_RDWR=socket.SHUT_RDWR))
    monkeypatch.setattr(mv, "CONNECT_SECONDS", 0.7)
    feed = mv._Feed(mv._Target(LAN, 80, "/f", 1000), mv._Newest(time.monotonic))
    with pytest.raises(TimeoutError):
        feed._session()
    assert len(made) == 1 and made[0].timeouts == [0.7] and made[0].address == (LAN, 80) and made[0].closed


# ---- the address text of IPv6 is never accepted ------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [f"::ffff:{dotted(8, 8, 8, 8)}", f"::ffff:{LAN}", f"::ffff:{dotted(127, 0, 0, 1)}",
                                  "::FFFF:7f00:1", "::ffff:0:0", "::", "::1", "fd00::1", "fe80::1", f"[::ffff:{LAN}]"])
def test_no_text_of_an_ipv6_address_is_accepted_also_not_one_that_maps_an_allowed_address(text):
    assert mv.address_allowed(text) is False
    assert mv.pick_address([text]) is None
    assert mv.pick_address([LAN, text]) is None and mv.pick_address([text, LAN]) is None


# ---- the description's `live` ----------------------------------------------------------------------------------------------

def test_live_false_is_stopped_and_live_must_be_true_or_false():
    assert choose_variant(good())[0] == "ok"
    stopped = good()
    stopped["live"] = False
    status, got = choose_variant(stopped)
    assert status == "stopped" and got["host"] == LAN         # the variant it would play is still chosen
    for odd in (None, 1, 0, "true", "false", [], {}, 1.0):
        d = good()
        d["live"] = odd
        assert choose_variant(d) == ("bad", None), odd
    d = good()
    del d["live"]
    assert choose_variant(d) == ("bad", None)
    gone = good(codec="h264")
    gone["live"] = False
    assert choose_variant(gone)[0] == "unsupported"           # nothing this tier can play: that comes first
    other = good()
    other["live"], other["schema"] = False, "composeio.media/2"
    assert choose_variant(other)[0] == "unsupported"


def test_live_false_makes_no_connection_and_shows_no_signal_black(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, f.description(live=False), **LONG)
    assert w.lane == "no_signal" and w._box.feed is None
    time.sleep(0.3)                                          # a wait for the absence of a connection
    assert f.times == []
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    assert not rgb_of(c).any()
    assert w.on_descriptor(f.description(live=False)) == "same" and f.times == []
    assert w.stop() is True


def test_live_turning_true_connects_and_turning_false_ends_the_feed_and_forgets_the_picture(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, f.description(live=False), **LONG)
    assert w.on_descriptor(f.description(live=True)) == "ok"
    assert live(w) and len(f.times) == 1
    thread = w._box.feed
    assert w.on_descriptor(f.description(live=True)) == "same"
    assert w.on_descriptor(f.description(live=False)) == "stopped"
    assert w.lane == "no_signal" and w._box.feed is None and w._slot.view().seq == 0
    thread.join(DEADLINE)
    assert not thread.is_alive() and f.closed[0].wait(DEADLINE)
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    assert not rgb_of(c).any()
    assert w.on_descriptor(f.description(live=True)) == "ok"   # connects again
    assert live(w) and len(f.times) == 2


def test_a_description_without_a_boolean_live_is_bad_and_changes_nothing(feeds):
    f = feeds(still(jpeg()))
    w = feeds.widget(f, **LONG)
    assert live(w)
    for odd in (None, 1, "true"):
        d = json.loads(f.description())
        d["live"] = odd
        assert w.on_descriptor(json.dumps(d)) == "bad"
    d = json.loads(f.description())
    del d["live"]
    assert w.on_descriptor(json.dumps(d)) == "bad"
    assert w.lane == "live" and len(f.times) == 1             # the running feed is as it was


# ---- an answer with a transfer coding of chunks is refused ---------------------------------------------------------------------
# http.client reads the chunk framing (size lines, extensions, trailers) by itself inside one read, so no total
# limit of this widget reaches it.  The widget does not take such an answer for a feed at all.

def _chunk(data: bytes) -> bytes:
    return b"%x\r\n" % len(data) + data + b"\r\n"


def _chunked_feed(coding, extra=()):
    """A correct feed: every part inside a chunk, the head says `coding`."""
    def behave(h, srv, idx):
        head(h, extra=[("Transfer-Encoding", coding), *extra])
        while not srv.stop.is_set():
            h.wfile.write(_chunk(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg())
                                 + jpeg() + b"\r\n"))
            h.wfile.flush()
            time.sleep(0.05)
    return behave


def _chunked_trickle(kind):
    """What one read1() of http.client would follow for ever: a size line, trailer lines or an extension that
    never ends, one byte every 0.1 s (each inside the idle limit)."""
    def behave(h, srv, idx):
        head(h, extra=[("Transfer-Encoding", "chunked")])
        h.wfile.write({"size": b"", "trailer": b"0\r\n", "extension": b"5;"}[kind])
        while not srv.stop.is_set():
            h.wfile.write(b"0" if kind == "size" else b"x" if kind == "extension" else b"X-T: a\r\n")
            h.wfile.flush()
            time.sleep(0.1)
    return behave


def _refused_as_chunked(feeds, monkeypatch, behave, secs):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    f = feeds(behave)
    t0 = time.monotonic()
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1)
    assert f.closed[0].wait(secs), "a chunked answer was kept open"
    assert time.monotonic() - t0 < secs
    assert f.wait_connections(2)                                 # asked again, after the pause as after any failure
    feed = w._box.feed
    assert wait_for(lambda: feed.last_error == "cut: chunked")
    assert feed.errors == 0 and w.lane == "starting" and w._slot.view().seq == 0
    c = make_canvas(96, 64)
    w.draw(c, Rect(0, 0, 96, 64))
    assert not rgb_of(c).any()                                   # no picture shown
    return w


@pytest.mark.parametrize("kind", ["size", "trailer", "extension"])
def test_a_chunked_source_that_trickles_is_refused_at_once_with_the_limits_far_away(feeds, monkeypatch, kind):
    monkeypatch.setattr(mv, "PART_SECONDS", 60.0)               # only the refusal itself can end it quickly
    monkeypatch.setattr(mv, "READ_SECONDS", 60.0)
    _refused_as_chunked(feeds, monkeypatch, _chunked_trickle(kind), 8.0)


@pytest.mark.parametrize("coding, extra", [
    ("chunked", ()), ("Chunked", ()), ("CHUNKED", ()), ("cHuNkEd", ()), (" chunked ", ()), ("gzip, chunked", ()),
    ("gzip,CHUNKED", ()), ("chunked, gzip", ()), ("chunked;q=1", ()), ("identity, Chunked", ()),
    ("chunked", [("Content-Length", "100000")]),                # both: the chunks win, so it is chunked
    ("gzip, chunked", [("Content-Length", "100000")]),
    ("chunked", [("Transfer-Encoding", "identity")]),           # two lines: they are one list
    ("identity", [("Transfer-Encoding", "chunked")]),
])
def test_a_correct_chunked_feed_is_refused_in_every_form_of_the_header_and_shows_no_picture(feeds, monkeypatch, coding, extra):
    _refused_as_chunked(feeds, monkeypatch, _chunked_feed(coding, extra), 8.0)


def test_a_feed_with_a_transfer_coding_that_is_not_chunked_still_plays(feeds):
    f = feeds(lambda h, srv, idx: (head(h, extra=[("Transfer-Encoding", "identity")]), part(h, jpeg()), hold(h, srv)))
    w = feeds.widget(f, **LONG)
    assert live(w)


def test_the_chunked_rule_is_one_function_of_the_head_alone():
    class Resp:
        def __init__(self, chunked, value):
            self.chunked, self._value = chunked, value

        def getheader(self, name, default=None):
            return self._value if name == "Transfer-Encoding" else default

    for chunked, value, want in [(False, None, False), (False, "", False), (False, "identity", False),
                                 (False, "gzip", False), (False, "chunkedx", False), (False, "xchunked", False),
                                 (True, None, True), (False, "chunked", True), (False, "gzip, chunked", True),
                                 (False, "Chunked;a=b, gzip", True), (False, "gzip ,\tCHUNKED", True)]:
        assert mv._is_chunked(Resp(chunked, value)) is want, (chunked, value)


# ---- gaps closed: the delimiter, the lane after a stop, a connect that times out, the bind of the test servers ----

def _delimited_by(delimiter: bytes, boundary: str):
    data = jpeg()

    def behave(h, srv, idx):
        head(h, ctype=f"multipart/x-mixed-replace; boundary={boundary}")
        h.wfile.write(delimiter + b"\r\nContent-Length: %d\r\n\r\n" % len(data) + data + b"\r\n")
        h.wfile.flush()
        hold(h, srv)
    return behave


def test_a_boundary_that_starts_with_two_dashes_has_its_delimiter_with_four(feeds):
    """The boundary --x is delimited by ----x (the two dashes the protocol adds), and a feed that sends just --x
    is understood too (the test above)."""
    f = feeds(_delimited_by(b"----x", "--x"))
    w = feeds.widget(f, **LONG)
    assert live(w)


@pytest.mark.parametrize("delimiter", [b"---x", b"--y", b"----y", b"-----x", b"x"])
def test_a_delimiter_that_is_neither_form_is_cut(feeds, monkeypatch, delimiter):
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 0.05)
    f = feeds(_delimited_by(delimiter, "--x"))
    w = feeds.widget(f, **LONG)
    assert f.wait_connections(1) and f.closed[0].wait(DEADLINE)
    assert f.wait_connections(2)
    assert w.lane == "starting" and w._slot.view().seq == 0
    assert wait_for(lambda: w._box.feed.last_error == "cut: delimiter")


def test_the_lane_after_stop_with_no_picture_reads_starting(feeds):
    f = feeds(lambda h, srv, i: (head(h), hold(h, srv)))        # a feed that never sends a picture
    w = feeds.widget(f, **LONG)
    assert w.lane == "starting"
    assert f.wait_connections(1)
    assert w.stop(DEADLINE) is True
    assert w._box.feed is None and w.lane == "starting"          # stopped, not gone: the description is still held


def test_a_connect_that_times_out_is_one_error_with_its_name(monkeypatch):
    calls = []

    def times_out(ip, port, seconds):
        calls.append((ip, port, seconds))
        raise TimeoutError("timed out")

    monkeypatch.setattr(mv, "_open_socket", times_out)
    monkeypatch.setattr(mv, "BACKOFF_FIRST", 60.0)               # one attempt only: the pause after it is long
    w = MediaViewWidget("view", json.dumps(good()), MediaViewOptions(**LONG))
    try:
        thread = w._box.feed
        assert wait_for(lambda: thread.errors == 1)
        assert thread.last_error == "TimeoutError"
        assert len(calls) == 1 and calls[0][:2] == (LAN, 80)
        assert thread.errors == 1 and thread.connections == 0 and w.lane == "starting"
    finally:
        w.stop(2.0)


def test_the_test_feed_servers_make_no_reverse_name_lookup_when_they_bind(feeds, no_outside_network):
    f = feeds(still(jpeg()))                                      # the guard fails this test at its end on a lookup
    assert f.httpd.server_name == "127.0.0.1" and f.httpd.server_port == f.port
    assert no_outside_network == []


def test_the_guard_notes_the_reverse_lookup_of_a_plain_http_server(no_outside_network):
    noted = no_outside_network
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)     # HTTPServer.server_bind: getfqdn
    server.server_close()
    assert noted and all(kind == "lookup" for kind, _ in noted)
    noted.clear()                                                # this refusal was the point of this test
