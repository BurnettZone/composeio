"""Independent checks of the transport's deadline, framing and byte caps, derived from the
spec text rather than from the implementation's own tests.

Timings are printed with -s. The connect-phase tests skip themselves where TEST-NET-1
(192.0.2.x) does not drop packets. ``test_short_content_length_body_what_callers_report``
asserts that both callers report a body cut short of its Content-Length as ``unreachable``.
"""
from __future__ import annotations

import gc
import json
import os
import select
import shutil
import socket
import ssl
import threading
import time
import warnings
from pathlib import Path

import pytest

from compose_plugins import plugin_list as pl
from compose_plugins.plugin_list import ListSource, ListUnreadable, TransportError
from plist_helpers import make_ca

MAX = 1048576


# --------------------------------------------------------------------------- #
# fixtures: a test CA and a raw server whose every byte the test times
# --------------------------------------------------------------------------- #
def qa_pki(d: Path, tool: "str | None" = None) -> Path:
    """ca.pem, srv.pem and srv.key for 127.0.0.1, and other.pem (an unrelated CA), in ``d``.

    Made by the one generator of the plug-in list's tests, :func:`plist_helpers.make_ca`,
    which names every extension itself: a certificate left to the openssl program's
    defaults lacks the Authority Key Identifier with OpenSSL 1.1.1, LibreSSL and OpenSSL 4,
    and Python 3.13's strict default context then refuses it (test_plist_test_pki.py)."""
    make_ca(d, tool)
    (d / "other").mkdir()
    unrelated = make_ca(d / "other", tool, "compose-plugins plist unrelated CA")[0]
    shutil.copyfile(unrelated, d / "other.pem")   # negative control
    return d


@pytest.fixture(scope="session")
def pki(tmp_path_factory):
    return qa_pki(tmp_path_factory.mktemp("pki"))


@pytest.fixture
def ctx(pki):
    return ssl.create_default_context(cafile=str(pki / "ca.pem"))


@pytest.fixture(autouse=True)
def close_servers(monkeypatch):
    """Closes every ``Srv`` a test made. Left open, their sockets push the descriptors of later
    tests past 63, where test_wave2_runner's hostile children stop looking for the host link."""
    made, init = [], Srv.__init__

    def recording(self, *args, **kwargs):
        init(self, *args, **kwargs)
        made.append(self)
    monkeypatch.setattr(Srv, "__init__", recording)
    yield
    for srv in made:
        srv.stop.set()
        srv.sock.close()


class Srv:
    """Accepts TCP; if tls, wraps; reads the request head; calls handler(self, sock, path)."""

    def __init__(self, pki, handler, tls=True):
        self.handler, self.tls = handler, tls
        self.sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.sctx.load_cert_chain(str(pki / "srv.pem"), str(pki / "srv.key"))
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.accepts, self.heads, self.eof_at, self.lock = 0, [], [], threading.Lock()
        self.stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def url(self, path="/l"):
        return f"https://127.0.0.1:{self.port}{path}"

    def _loop(self):
        while not self.stop.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                self.accepts += 1
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        try:
            if not self.tls:
                self.handler(self, c, None)
                return
            s = self.sctx.wrap_socket(c, server_side=True)
            s.settimeout(30)
            data = b""
            while b"\r\n\r\n" not in data:
                got = s.recv(4096)
                if not got:
                    return
                data += got
            with self.lock:
                self.heads.append(data)
            self.handler(self, s, data.split(b" ", 2)[1].decode())
        except (OSError, ssl.SSLError):
            pass
        finally:
            for x in (locals().get("s"), c):
                try:
                    if x is not None:
                        x.close()
                except OSError:
                    pass

    def close(self):
        self.stop.set()
        self.sock.close()


def send(s, data: bytes):
    s.sendall(data)


def head(status=200, headers=(), close=True):
    h = f"HTTP/1.1 {status} X\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
    return (h + ("Connection: close\r\n" if close else "") + "\r\n").encode()


def drip(s, data: bytes, every=0.25):
    for i in range(len(data)):
        s.sendall(data[i:i + 1])
        time.sleep(every)


def good_list(n_pad: int = 0) -> bytes:
    body = json.dumps({"list_version": 1, "plugins": []}).encode()
    return body + b" " * n_pad


def read(url, ctx):
    return pl.read_list(ListSource("qa", url), transport=pl.https_transport(ssl_context=ctx))


def timed(fn):
    t = time.monotonic()
    try:
        return fn(), time.monotonic() - t
    except Exception as exc:      # noqa: BLE001
        return exc, time.monotonic() - t


@pytest.fixture
def one_second(monkeypatch):
    monkeypatch.setattr(pl, "LIST_TIMEOUT_S", 1)


def assert_timeout(res, el, label):
    print(f"\n[{label}] -> {type(res).__name__} {getattr(res, 'code', '')} in {el:.3f}s")
    assert isinstance(res, ListUnreadable), res
    assert res.code == "timeout", res
    assert el < 2.0, el            # SCEN-PLIST-TRANSPORT-SLOW-DRIP: the limit plus 1 s


# --------------------------------------------------------------------------- #
# 1. the deadline, per phase
# --------------------------------------------------------------------------- #
LONG = b"x" * 60          # 60 bytes at 0.25 s = 15 s if not cut


def test_drip_headers(pki, ctx, one_second):
    srv = Srv(pki, lambda sv, s, p: drip(s, b"HTTP/1.1 200 OK\r\nX-Pad: " + LONG + b"\r\n\r\n"))
    res, el = timed(lambda: read(srv.url(), ctx))
    assert_timeout(res, el, "header drip")
    srv.close()


@pytest.mark.parametrize("framing", ["content-length", "chunked", "close"])
def test_drip_body(pki, ctx, one_second, framing):
    body = good_list(60)

    def h(sv, s, p):
        if framing == "content-length":
            send(s, head(200, [("Content-Length", len(body))]))
            drip(s, body)
        elif framing == "chunked":
            send(s, head(200, [("Transfer-Encoding", "chunked")]))
            for b in body:
                s.sendall(b"1\r\n" + bytes([b]) + b"\r\n")
                time.sleep(0.25)
            s.sendall(b"0\r\n\r\n")
        else:
            send(s, head(200))
            drip(s, body)
    srv = Srv(pki, h)
    res, el = timed(lambda: read(srv.url(), ctx))
    assert_timeout(res, el, f"body drip {framing}")
    srv.close()


def test_drip_tls_handshake(pki, ctx, one_second):
    """A TLS record header announcing 16 KiB, then one byte every 0.25 s (TCP only, no TLS on our side)."""
    def h(sv, c, p):
        c.recv(4096)                                     # ClientHello
        c.sendall(b"\x16\x03\x03\x40\x00")
        drip(c, b"\x02" * 60)
    srv = Srv(pki, h, tls=False)
    res, el = timed(lambda: read(srv.url(), ctx))
    assert_timeout(res, el, "TLS handshake drip")
    srv.close()


def test_stall_after_accept_before_tls(pki, ctx, one_second):
    srv = Srv(pki, lambda sv, c, p: time.sleep(15), tls=False)
    res, el = timed(lambda: read(srv.url(), ctx))
    assert_timeout(res, el, "silent after accept")
    srv.close()


def _blackhole_reaches():
    """True iff a TCP connect to TEST-NET-1 hangs (no RST, no unreachable) here."""
    s = socket.socket()
    s.settimeout(1.0)
    t = time.monotonic()
    try:
        s.connect(("192.0.2.1", 443))
        return False
    except TimeoutError:
        return time.monotonic() - t > 0.9
    except OSError:
        return False
    finally:
        s.close()


def test_connect_phase_single_address(ctx, one_second):
    if not _blackhole_reaches():
        pytest.skip("192.0.2.1 does not black-hole on this network")
    res, el = timed(lambda: read("https://192.0.2.1/l", ctx))
    assert_timeout(res, el, "connect blackhole, one address")


def test_connect_phase_several_addresses(ctx, one_second, monkeypatch):
    """A list host may be any https host; its name may resolve to several addresses, all black-holed.
    Name RESOLUTION is outside the deadline (accepted), but CONNECT is inside it."""
    if not _blackhole_reaches():
        pytest.skip("192.0.2.x does not black-hole on this network")
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        if host == "many.qa.invalid":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"192.0.2.{i}", port)) for i in (1, 2, 3, 4)]
        return real(host, port, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    res, el = timed(lambda: read("https://many.qa.invalid/l", ctx))
    print(f"\n[connect blackhole, four addresses] -> {type(res).__name__} {getattr(res, 'code', '')} in {el:.3f}s")
    assert isinstance(res, ListUnreadable)
    assert res.code == "timeout", res
    assert el < 2.0, el


# --------------------------------------------------------------------------- #
# redirect chains share one deadline
# --------------------------------------------------------------------------- #
def chain(pki, hops, last, per_hop_delay=0.0):
    """hop i redirects to hop i+1; the last runs `last`."""
    def h(sv, s, p):
        i = int(p.strip("/h"))
        time.sleep(per_hop_delay)
        if i < hops:
            send(s, head(302, [("Location", sv.url(f"/h{i + 1}")), ("Content-Length", 0)]))
        else:
            last(s)
    return Srv(pki, h)


def test_redirect_chain_drips_on_fifth_hop(pki, ctx, one_second):
    srv = chain(pki, 5, lambda s: (send(s, head(200)), drip(s, good_list(60))))
    res, el = timed(lambda: read(srv.url("/h0"), ctx))
    assert_timeout(res, el, "5 redirects, 5th hop target drips")
    assert srv.accepts == 6
    srv.close()


def test_redirect_hops_each_slow_share_one_deadline(pki, ctx, one_second):
    """Each hop answers in 0.3 s (prompt for a per-hop limit); 5 hops = 1.5 s + last > 1 s overall."""
    srv = chain(pki, 5, lambda s: (send(s, head(200)), send(s, good_list())), per_hop_delay=0.3)
    res, el = timed(lambda: read(srv.url("/h0"), ctx))
    assert_timeout(res, el, "5 hops at 0.3 s each")
    assert srv.accepts <= 5, srv.accepts
    srv.close()


def test_redirect_chain_fast_control(pki, ctx, one_second):
    """Negative control: the same chain, prompt, is read."""
    srv = chain(pki, 5, lambda s: (send(s, head(200)), send(s, good_list())))
    res, el = timed(lambda: read(srv.url("/h0"), ctx))
    print(f"\n[5 prompt redirects] -> {type(res).__name__} in {el:.3f}s")
    assert isinstance(res, pl.ParsedList), res
    srv.close()


# --------------------------------------------------------------------------- #
# at the deadline: never a short body, never timeout for a body done in time
# --------------------------------------------------------------------------- #
def _sink_call(url, ctx, timeout_s, max_bytes=8 << 20):
    got = bytearray()
    t = pl.https_transport(ssl_context=ctx)
    try:
        t(url, sink=got.extend, max_bytes=max_bytes, timeout_s=timeout_s, max_redirects=5)
        return ("ok", bytes(got))
    except TransportError as exc:
        return (exc.code, bytes(got))


# REQ-PLIST-TRANSPORT: the deadline covers connect, TLS, headers and body, so it runs from the
# CALL. Its three uses of time (the end, the timer that shuts the call's sockets down, and the time
# left handed to each socket's timeout) come from one seam, pl._deadline_clock. The tests below
# drive all three from ONE fake clock, so where a body ends against the deadline is exact and owes
# nothing to how fast the machine is. One test on real clocks follows them, with wide margins.
FRAMINGS = ["content-length", "chunked", "close"]
START = 1000.0       # the fake clock when a call begins
T = 8.0              # the deadline, in seconds of the fake clock
CONNECT_S = 1.0      # each connect attempt takes this much of it
HEAD_AT = 2.0        # the server answers (its head and the body's first half) at START + HEAD_AT
EPS = 2.0 ** -20     # about 1 us; START + T +- EPS is exact in binary


class FakeClock:
    """A fake monotonic clock and its timers, for the deadline's one seam. It moves only when the
    test moves it (:meth:`set`, :meth:`advance`), and a timer due by then fires in the thread that
    moved it, before the move returns, as a real timer at that instant would."""

    def __init__(self):
        self.start, self.now, self.timers, self.sock_timeouts = START, START, [], []
        self.lock = threading.Lock()

    def monotonic(self):
        with self.lock:
            return self.now

    def Timer(self, interval, function):      # noqa: N802 -- threading.Timer's own name
        return _FakeTimer(self, interval, function)

    def set(self, offset):
        """Moves the clock forward to ``offset`` s after the call began (never back)."""
        self._move(self.start + offset)

    def advance(self, seconds):
        with self.lock:
            target = self.now + seconds
        self._move(target)

    def _move(self, target):
        with self.lock:
            self.now = max(self.now, target)
            due = [t for t in self.timers if t.armed and t.due <= self.now]
        for t in due:
            t.fire()


class _FakeTimer:
    """What the deadline uses of threading.Timer (daemon, start, cancel), on a FakeClock."""

    def __init__(self, clock, interval, function):
        self.clock, self.interval, self.function = clock, interval, function
        self.daemon, self.armed, self.due, self.fired_at = False, False, None, None

    def start(self):
        with self.clock.lock:
            self.due, self.armed = self.clock.now + self.interval, True
            self.clock.timers.append(self)
        self.clock.advance(0.0)            # a timer already due fires now

    def cancel(self):
        with self.clock.lock:
            self.armed = False

    def fire(self):
        with self.clock.lock:
            if not self.armed:
                return
            self.armed, self.fired_at = False, self.clock.now
        self.function()


class _ClockWhoseTimerNeverFires(FakeClock):
    """A FakeClock whose timers are armed but never fire, like a timer thread that has not woken
    yet: the deadline's end time, checked by ``left()``, must then end the call by itself."""

    def _move(self, target):
        with self.lock:
            self.now = max(self.now, target)


@pytest.fixture
def fake_deadline(monkeypatch):
    """``fake_deadline()`` gives the FakeClock of the NEXT transport call (``fake_deadline(kind)``
    one of that FakeClock subclass). Each connect attempt takes CONNECT_S of it, and the timeout
    the connect handed to its socket is kept in ``clock.sock_timeouts``."""
    state = {}
    monkeypatch.setattr(pl, "_deadline_clock", lambda: (state["clock"].monotonic, state["clock"].Timer))
    real = pl._Deadline.connect

    def connect(self, address, timeout, source_address=None):
        state["clock"].advance(CONNECT_S)
        sock = real(self, address, timeout, source_address)
        state["clock"].sock_timeouts.append(sock.gettimeout())
        return sock
    monkeypatch.setattr(pl._Deadline, "connect", connect)

    def new(kind=FakeClock):
        state["clock"] = kind()
        return state["clock"]
    return new


def _framed(framing, body):
    """(the head with the body's first half, the rest of the body) in ``framing``."""
    half = len(body) // 2
    if framing == "content-length":
        return head(200, [("Content-Length", len(body))]) + body[:half], body[half:]
    if framing == "chunked":
        rest = body[half:]
        return (head(200, [("Transfer-Encoding", "chunked")]) + f"{half:x}\r\n".encode() + body[:half] + b"\r\n",
                f"{len(rest):x}\r\n".encode() + rest + b"\r\n0\r\n\r\n")
    return head(200) + body[:half], body[half:]


def _cut_seen(s, wait):
    """True when the client's socket was shut down (its end of the connection is readable, at EOF)
    within ``wait`` s of real time. The deadline's timer shuts it down in the thread that moved the
    clock, before the move returned, so a cut is here at once; ``wait`` only bounds a fault."""
    if not select.select([s], [], [], wait)[0]:
        return False
    try:
        return s.recv(1) == b""
    except OSError:            # ssl.SSLError is one: an EOF in the middle of TLS
        return True


class _FakeServer:
    """A TLS server on loopback whose handler moves the call's FakeClock. ``plans[path]`` says what
    the call of that path gets: its clock, then either ``redirect`` (a 302 there) or ``steps``,
    each ("at", offset) to move the clock, ("cut", wait) to note whether the client's socket was
    shut down yet, or ("rest", None) to send the rest of the body."""

    def __init__(self, pki, body, framing):
        self.plans, self.body, self.framing = {}, body, framing
        self.srv = Srv(pki, self._handle)

    def _handle(self, sv, s, path):
        r = self.plans[path]
        r["began"] = True
        try:
            r["clock"].set(HEAD_AT)
            if "redirect" in r:
                send(s, head(302, [("Location", r["redirect"]), ("Content-Length", 0)]))
                return
            first, rest = _framed(self.framing, self.body)
            send(s, first)
            for step, arg in r["steps"]:
                if step == "at":
                    r["clock"].set(arg)
                elif step == "cut":
                    r["cut"].append(_cut_seen(s, arg))
                else:
                    send(s, rest)
        finally:
            r["done"].set()

    def plan(self, path, clock, steps=(), redirect=None):
        self.plans[path] = dict(clock=clock, steps=list(steps), cut=[], done=threading.Event())
        if redirect:
            self.plans[path]["redirect"] = self.srv.url(redirect)
        return self.plans[path]

    def call(self, ctx, path, sink=None):
        """One transport call of ``path`` (planned first), with the deadline T: (code, the bytes the
        sink got). It then waits for the server's handler of each planned path, if that began."""
        got = bytearray()
        try:
            pl.https_transport(ssl_context=ctx)(self.srv.url(path), sink=sink or got.extend, max_bytes=8 << 20,
                                                timeout_s=T, max_redirects=5)
            code = "ok"
        except TransportError as exc:
            code = exc.code
        for p, r in self.plans.items():
            assert "began" not in r or r["done"].wait(10), f"{p}: the server's handler did not finish"
        return code, bytes(got)


def _last_part_at(srv, new_clock, ctx, n, offset):
    """The body's second half sent at ``offset`` s after the call began: (code, bytes got)."""
    srv.plan(f"/c{n}", new_clock(), [("at", offset), ("rest", None)])
    return srv.call(ctx, f"/c{n}")


@pytest.mark.parametrize("framing", FRAMINGS)
def test_last_part_at_deadline_minus_epsilon_is_ok_and_whole(pki, ctx, fake_deadline, framing):
    """The body's last part arrives 1 us before the deadline (connect and the server's answer
    inside it): the call is ok and the sink holds the body, byte for byte."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    code, got = _last_part_at(srv, fake_deadline, ctx, 0, T - EPS)
    assert code == "ok", code
    assert got == body, f"{len(got)} bytes, {'the same length' if len(got) == len(body) else 'short'}, not the body"


@pytest.mark.parametrize("framing", FRAMINGS)
def test_last_part_at_deadline_plus_epsilon_is_timeout_never_before(pki, ctx, fake_deadline, framing):
    """The clock stands 1 us before the deadline with the body half sent: the call's socket is not
    cut. Then 1 us after it, when the last part is sent: the call is a timeout."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    plan = srv.plan("/c0", fake_deadline(), [("at", T - EPS), ("cut", 0.2), ("at", T + EPS), ("rest", None)])
    code, got = srv.call(ctx, "/c0")
    assert plan["cut"] == [False], "the call's socket was cut before the deadline"
    assert code == "timeout", (code, len(got), got == body)


@pytest.mark.parametrize("framing", FRAMINGS)
def test_sweep_around_deadline_at_fixed_points(pki, ctx, fake_deadline, framing):
    """The body's last part sent at fixed points from well before the deadline to well after it.
    Before it: ok and whole, byte for byte. At it and after: timeout, never a body of any kind."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    points = [HEAD_AT, T / 2, T - 2.0 ** -6, T - EPS, T, T + EPS, T + 2.0 ** -6, 1.5 * T]
    seen = {}
    for n, offset in enumerate(points):
        code, got = _last_part_at(srv, fake_deadline, ctx, n, offset)
        seen[offset - T] = "ok whole" if code == "ok" and got == body else f"{code} {len(got)} bytes"
    print(f"\n[{framing}, last part at deadline +] " + "; ".join(f"{d:+.7f}: {c}" for d, c in seen.items()))
    want = {offset - T: "ok whole" if offset < T else "timeout" for offset in points}
    wrong = {d: c for d, c in seen.items() if not c.startswith(want[d])}
    assert not wrong, f"{len(wrong)} of {len(points)} points wrong (want {want}): {wrong}"


@pytest.mark.parametrize("framing", FRAMINGS)
def test_timer_cuts_the_sockets_at_the_deadline(pki, ctx, fake_deadline, framing):
    """The server sends half the body and then nothing. The deadline's timer is set for exactly the
    deadline; 1 us before it the call's socket is still open; at it, the socket is shut down (the
    server sees the client's end at EOF while it still holds the rest) and the call is a timeout."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    clock = fake_deadline()
    plan = srv.plan("/c0", clock, [("at", T - EPS), ("cut", 0.2), ("at", T), ("cut", 2.0)])
    code, got = srv.call(ctx, "/c0")
    assert [t.interval for t in clock.timers] == [T], f"timers on the deadline's clock: {[t.interval for t in clock.timers]}"
    assert plan["cut"] == [False, True], f"socket cut 1 us before / at the deadline: {plan['cut']}"
    assert clock.timers[0].fired_at == START + T, clock.timers[0].fired_at
    assert code == "timeout", (code, len(got))


@pytest.mark.parametrize("framing", FRAMINGS)
def test_short_body_is_never_taken_as_whole(pki, ctx, fake_deadline, framing):
    """Half the body is sent, the clock passes the deadline, and the server closes its end: the
    body is short, so the call is a timeout and never ok, whatever the framing says."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    srv.plan("/c0", fake_deadline(), [("at", T + EPS)])
    code, got = srv.call(ctx, "/c0")
    assert code == "timeout", (code, len(got))
    assert len(got) < len(body)


@pytest.mark.parametrize("framing", FRAMINGS)
def test_stall_past_deadline_after_last_byte_is_timeout(pki, ctx, fake_deadline, framing):
    """The whole body arrives 1 us before the deadline, but the sink holds its last byte until the
    clock is past the deadline: the call is a timeout, never ok."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    clock, got = fake_deadline(), bytearray()

    def slow_sink(chunk):
        got.extend(chunk)
        if len(got) >= len(body):
            clock.set(T + EPS)
    srv.plan("/c0", clock, [("at", T - EPS), ("rest", None)])
    code, _ = srv.call(ctx, "/c0", sink=slow_sink)
    assert bytes(got) == body, "the body did not reach the sink: this test did not stall where it means to"
    assert code == "timeout", code


@pytest.mark.parametrize("offset,want", [(T - EPS, "ok"), (T + EPS, "timeout")])
def test_deadline_spans_redirects_on_one_clock(pki, ctx, fake_deadline, offset, want):
    """A redirect answered at HEAD_AT, then the second address's body ending 1 us either side of the
    deadline: ONE deadline for both hops, and each hop's socket is given the time left on it."""
    body = os.urandom(64 * 1024)
    srv = _FakeServer(pki, body, "content-length")
    clock = fake_deadline()
    srv.plan("/c0", clock, [("at", offset), ("rest", None)])
    srv.plan("/r0", clock, redirect="/c0")
    code, got = srv.call(ctx, "/r0")
    # hop 1 connects at 0 (+CONNECT_S); hop 2 at HEAD_AT, its answer (+CONNECT_S)
    assert clock.sock_timeouts == [(START + T) - (START + CONNECT_S), (START + T) - (START + HEAD_AT + CONNECT_S)]
    assert code == want, (code, len(got))
    assert code != "ok" or got == body, f"{len(got)} bytes, not the body"


def test_socket_timeout_is_the_time_left_on_the_deadline_clock(pki, ctx, fake_deadline):
    """The connect takes CONNECT_S of the clock first: the socket's timeout is the time left on
    the deadline then, exactly, not the whole limit."""
    srv = _FakeServer(pki, os.urandom(1024), "content-length")
    clock = fake_deadline()
    srv.plan("/c0", clock, [("rest", None)])
    code, _ = srv.call(ctx, "/c0")
    assert code == "ok", code
    assert clock.sock_timeouts == [(START + T) - (START + CONNECT_S)], clock.sock_timeouts


def test_the_deadline_clock_in_production_is_time_monotonic_and_threading_timer():
    """The fake-clock tests replace the seam, so its own body is pinned here: the deadline reads
    time.monotonic (never the wall clock, never a scaled clock) and arms threading.Timer itself,
    unwrapped, so the timer is set for exactly the limit."""
    got = pl._deadline_clock()
    assert type(got) is tuple and len(got) == 2, got
    assert got[0] is time.monotonic, f"the deadline's clock is {got[0]!r}, not time.monotonic"
    assert got[1] is threading.Timer, f"the deadline's timer is {got[1]!r}, not threading.Timer"


@pytest.mark.parametrize("framing", FRAMINGS)
def test_end_time_alone_times_the_call_out_when_the_timer_never_fires(pki, ctx, fake_deadline, framing):
    """The deadline's timer is armed for the limit but never fires, so no socket is cut and the
    whole body always reaches the sink. The end time alone decides: the body's last part 1 us
    before the deadline is ok; at the deadline and 1 us after it, the call is a timeout. The
    first half is read at HEAD_AT, so an end that moved on with each chunk would let them through."""
    body = os.urandom(256 * 1024)
    srv = _FakeServer(pki, body, framing)
    seen, want = {}, {-EPS: "ok", 0.0: "timeout", EPS: "timeout"}
    for n, d in enumerate(want):
        clock = fake_deadline(_ClockWhoseTimerNeverFires)
        code, got = _last_part_at(srv, lambda: clock, ctx, n, T + d)
        timers = [(t.interval, t.fired_at) for t in clock.timers]
        seen[d] = (code, "whole" if got == body else f"{len(got)} bytes, not the body", timers)
    print(f"\n[{framing}, the timer never fires, last part at deadline +] {seen}")
    wrong = {d: c for d, c in seen.items() if c != (want[d], "whole", [(T, None)])}
    assert not wrong, f"{len(wrong)} of {len(want)} points wrong (want {want}, the body whole, the timer armed for {T} and unfired): {wrong}"


def test_timer_cuts_every_socket_of_the_call_the_last_hop_too(pki, ctx, fake_deadline):
    """A 302 at HEAD_AT, then the second address sends half its body and nothing more: at the
    deadline the timer shuts down the second hop's socket too, not only the first one the call
    opened, and the call is a timeout."""
    body = os.urandom(64 * 1024)
    srv = _FakeServer(pki, body, "content-length")
    clock = fake_deadline()
    plan = srv.plan("/c0", clock, [("at", T - EPS), ("cut", 0.2), ("at", T), ("cut", 2.0)])
    srv.plan("/r0", clock, redirect="/c0")
    code, got = srv.call(ctx, "/r0")
    assert len(clock.sock_timeouts) == 2, f"{len(clock.sock_timeouts)} connects, not one per hop"
    assert plan["cut"] == [False, True], f"the second hop's socket cut 1 us before / at the deadline: {plan['cut']}"
    assert code == "timeout", (code, len(got))


def test_each_address_is_given_the_time_left_when_it_is_tried(pki, ctx, fake_deadline, monkeypatch):
    """The server's name resolves to two addresses. The first refuses the connect, and trying it
    takes 2 s of the clock; the second is then given the time left at that point, exactly
    8 - 1 - 2 = 5 s, not what was left when the first was tried."""
    srv = _FakeServer(pki, os.urandom(1024), "content-length")
    srv.plan("/c0", fake_deadline(), [("rest", None)])
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))        # bound, never listening: a connect to it is refused at once
    real, tried = socket.getaddrinfo, []

    def two_addresses(port):
        yield (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", dead.getsockname()[1]))
        tried.append("refused")
        srv.plans["/c0"]["clock"].advance(2.0)
        yield (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))

    def getaddrinfo(host, port, *a, **k):
        if (host, port) == ("127.0.0.1", srv.srv.port):
            return two_addresses(port)
        return real(host, port, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        code, _ = srv.call(ctx, "/c0")
    finally:
        dead.close()
    assert tried == ["refused"], "the first address was not tried and refused: this test did not try two"
    assert code == "ok", code
    clock = srv.plans["/c0"]["clock"]
    assert clock.sock_timeouts == [(START + T) - (START + CONNECT_S + 2.0)], clock.sock_timeouts


class _Calls:
    """One record per call, keyed by the request path ``/c<n>``: its plan and when it began (``t0``,
    on time.monotonic())."""

    def __init__(self):
        self.rec = {}

    def begin(self, n, **plan):
        self.rec[n] = dict(plan, t0=time.monotonic())
        return n

    def of(self, path):
        return self.rec[int(path.strip("/c"))]

    @staticmethod
    def until(r, offset):
        """Sleeps until ``offset`` s after the call began."""
        time.sleep(max(0.0, r["t0"] + offset - time.monotonic()))


REAL_T = 2.0         # the deadline of the one test on real clocks


def test_real_clock_last_part_at_half_the_deadline_is_whole_at_twice_it_is_timeout(pki, ctx):
    """Real clocks and sockets, wide margins: the body's second half is sent a quarter or half of
    the deadline after the call began (ok, and whole byte for byte), or at twice the deadline (a
    timeout, within the limit plus 1 s), in each framing. A slow machine only delays a send, and
    a send planned at half the deadline has the other half to arrive in; the exact cases are the
    fake-clock tests above. Each call ends by itself, so no call waits on a server it never
    reached, and a failure gives every wrong case with the counts."""
    body = os.urandom(256 * 1024)
    calls = _Calls()

    def h(sv, s, p):
        r = calls.of(p)
        first, rest = _framed(r["framing"], body)
        send(s, first)
        calls.until(r, r["last_at"])
        send(s, rest)
    srv = Srv(pki, h)
    rows = []
    for framing in FRAMINGS:
        for last_at in (REAL_T / 4, REAL_T / 2, 2 * REAL_T):
            n = calls.begin(len(rows), framing=framing, last_at=last_at)
            code, got = _sink_call(srv.url(f"/c{n}"), ctx, REAL_T)
            rows.append((framing, last_at, code, got == body, len(got), round(time.monotonic() - calls.rec[n]["t0"], 3)))
    srv.close()
    print("\n[real clock, deadline 2 s] " + "; ".join(f"{f} {a}: {c} whole={w} {el}s" for f, a, c, w, _, el in rows))
    in_time = [r for r in rows if r[1] < REAL_T]
    late = [r for r in rows if r[1] > REAL_T]
    bad_in_time = [r for r in in_time if r[2:4] != ("ok", True)]
    bad_late = [r for r in late if r[2] != "timeout" or not REAL_T / 2 <= r[5] < REAL_T + 1]
    assert not bad_in_time and not bad_late, (
        f"{len(bad_in_time)} of {len(in_time)} in time not ok and whole: {bad_in_time}; "
        f"{len(bad_late)} of {len(late)} late not a timeout within the limit plus 1 s: {bad_late}")


def test_server_sends_exactly_at_deadline_then_closes(pki, ctx):
    """Close-delimited body whose last byte and FIN arrive at ~the deadline: ok+whole or timeout, never short."""
    body = os.urandom(32 * 1024)
    results = []

    def h(sv, s, p):
        send(s, head(200) + body[:-100])
        time.sleep(0.5)
        send(s, body[-100:])
    srv = Srv(pki, h)
    for _ in range(20):
        code, got = _sink_call(srv.url(), ctx, 0.5)
        results.append(code)
        assert code == "timeout" or (code == "ok" and got == body), (code, len(got))
    print(f"\n[close-delimited, FIN at the deadline x20] {results}")
    srv.close()


# --------------------------------------------------------------------------- #
# leaks: threads, file descriptors, duplicated sockets
# --------------------------------------------------------------------------- #
def fds():
    return len(os.listdir("/dev/fd"))


def settle(baseline_threads, wait=3.0):
    t = time.monotonic()
    while threading.active_count() > baseline_threads and time.monotonic() - t < wait:
        time.sleep(0.05)
    return threading.active_count()


def _client_threads():
    return sorted(t.name for t in threading.enumerate() if t.name.startswith("Thread-") and "Timer" in type(t).__name__)


def _leak_drip(kind):
    def h(sv, s, p):
        if kind == "timeout-body-drip":
            send(s, head(200, [("Content-Length", 100)]))
        try:
            drip(s, b"y" * 100, every=0.02)
        except OSError:
            pass
    return h


def _leak_ok(sv, s, p):
    send(s, head(200, [("Content-Length", 2048)]) + b"z" * 2048)


def _leak_redirect_chain(sv, s, p):
    i = int(p.strip("/h") or 0)
    if i < 5:
        send(s, head(302, [("Location", sv.url(f"/h{i + 1}")), ("Content-Length", 0)]))
    else:
        send(s, head(200, [("Content-Length", 2)]) + b"ok")


def _leak_not_https(sv, s, p):
    send(s, head(302, [("Location", "http://127.0.0.1:9/x"), ("Content-Length", 0)]))


def _leak_handler(kind):
    """The server side of one leak-check kind."""
    if kind.startswith("timeout"):
        return _leak_drip(kind)
    return {"ok": _leak_ok, "redirect-chain": _leak_redirect_chain}.get(kind, _leak_not_https)


@pytest.mark.parametrize("kind", ["timeout-body-drip", "timeout-header-drip", "ok", "redirect-chain", "refused-not-https"])
def test_no_leak_after_100_calls(pki, ctx, kind):
    srv = Srv(pki, _leak_handler(kind))
    path = "/h0" if kind == "redirect-chain" else "/l"
    # warm up (imports, ssl) then measure
    _sink_call(srv.url(path), ctx, 0.2)
    time.sleep(0.3)
    gc.collect()
    t0, f0 = settle(threading.active_count()), fds()
    tcount_during = []
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always", ResourceWarning)
        codes = {}
        for _ in range(100):
            code, _got = _sink_call(srv.url(path), ctx, 0.2)
            codes[code] = codes.get(code, 0) + 1
            tcount_during.append(threading.active_count())
        srv.close()
        time.sleep(0.5)
        gc.collect()
    t1 = settle(t0, wait=5.0)
    f1 = fds()
    rw = [str(x.message) for x in w if issubclass(x.category, ResourceWarning) and f"laddr=('127.0.0.1', {srv.port})" not in str(x.message)]
    print(f"\n[{kind}] codes={codes} threads {t0}->{t1} (max during {max(tcount_during)}) fds {f0}->{f1} "
          f"ResourceWarnings={len(rw)} {rw[:2]}")
    expect = {"timeout-body-drip": "timeout", "timeout-header-drip": "timeout", "ok": "ok",
              "redirect-chain": "ok", "refused-not-https": "not-https"}[kind]
    assert codes == {expect: 100}, codes
    assert f1 <= f0 + 2, (f0, f1)      # +2 slack for the test's own listener churn
    assert t1 <= t0 + 1, (t0, t1)
    assert not rw, rw


def test_dup_socket_closed_when_call_ends(pki, ctx):
    """The server's side of the connection must see EOF once the call returns (no dup held open)."""
    seen = {}

    def h(sv, s, p):
        send(s, head(302, [("Location", sv.url("/b")), ("Content-Length", 0)], close=False)) if p == "/a" else \
            send(s, head(200, [("Content-Length", 2)], close=False) + b"ok")
        s.settimeout(5)
        t = time.monotonic()
        try:
            r = s.recv(1)
            seen[p] = ("eof" if r == b"" else "data", time.monotonic())
        except OSError as exc:
            seen[p] = (type(exc).__name__, time.monotonic())
    srv = Srv(pki, h)
    t0 = time.monotonic()
    code, got = _sink_call(srv.url("/a"), ctx, 3.0)
    t_ret = time.monotonic()
    time.sleep(0.5)
    print(f"\n[dup] code={code} returned at {t_ret - t0:.3f}s; server saw " +
          ", ".join(f"{k}: {v[0]} at {v[1] - t0:.3f}s" for k, v in sorted(seen.items())))
    assert code == "ok" and got == b"ok"
    assert set(seen) == {"/a", "/b"}
    for k, (what, at) in seen.items():
        assert what in ("eof", "ConnectionResetError", "SSLEOFError", "SSLZeroReturnError"), (k, what)
        assert at - t_ret < 0.4, (k, at - t_ret)
    srv.close()


# --------------------------------------------------------------------------- #
# 2. a 200 of any framing for real responses, and the byte cap
# --------------------------------------------------------------------------- #
def serve_body(pki, body: bytes, framing: str, declared: "int | None" = None, then_close=True):
    def h(sv, s, p):
        if framing == "content-length":
            send(s, head(200, [("Content-Length", declared if declared is not None else len(body))]) + body)
        elif framing == "chunked":
            out = head(200, [("Transfer-Encoding", "chunked")])
            for i in range(0, len(body), 70000):
                part = body[i:i + 70000]
                out += f"{len(part):x}\r\n".encode() + part + b"\r\n"
            send(s, out + (b"0\r\n\r\n" if then_close else b""))
        else:
            send(s, head(200) + body)
    return Srv(pki, h)


@pytest.mark.parametrize("framing", ["content-length", "chunked", "close"])
@pytest.mark.parametrize("pad", [0, 200000, "exact"])
def test_real_200_read_whole(pki, ctx, framing, pad):
    base = good_list()
    body = good_list(MAX - len(base)) if pad == "exact" else good_list(pad)
    if pad == "exact":
        assert len(body) == MAX
    srv = serve_body(pki, body, framing)
    got = bytearray()
    res, el = timed(lambda: pl.https_transport(ssl_context=ctx)(srv.url(), sink=got.extend, max_bytes=MAX,
                                                               timeout_s=10, max_redirects=5))
    assert res == srv.url(), res
    assert bytes(got) == body
    parsed = read(srv.url(), ctx)
    assert isinstance(parsed, pl.ParsedList)
    srv.close()


@pytest.mark.parametrize("framing", ["content-length", "chunked", "close"])
def test_one_over_max_refused_never_truncated(pki, ctx, framing):
    base = good_list()
    body = good_list(MAX + 1 - len(base))
    assert len(body) == MAX + 1
    srv = serve_body(pki, body, framing)
    got = bytearray()

    def sink(c):
        got.extend(c)
    res = None
    try:
        pl.read_list(ListSource("qa", srv.url()), transport=pl.https_transport(ssl_context=ctx))
    except ListUnreadable as exc:
        res = exc
    assert res is not None and res.code == "too-large", res
    # the transport alone, with a recording sink
    try:
        pl.https_transport(ssl_context=ctx)(srv.url(), sink=sink, max_bytes=MAX, timeout_s=10, max_redirects=5)
        raise AssertionError("accepted")
    except TransportError as exc:
        assert exc.code == "too-large"
    assert len(got) <= MAX, len(got)
    srv.close()


def test_content_length_short_body_refused(pki, ctx):
    """Content-Length 1000, 500 bytes then close: never taken as a whole body."""
    srv = serve_body(pki, b"{" + b" " * 499, "content-length", declared=1000)
    code, got = _sink_call(srv.url(), ctx, 5)
    print(f"\n[CL short] {code} {len(got)}")
    assert code != "ok"
    with pytest.raises(ListUnreadable) as e:
        read(srv.url(), ctx)
    assert e.value.code in ("unreachable",), e.value.code
    srv.close()


def test_chunked_without_terminal_chunk_refused(pki, ctx):
    srv = serve_body(pki, good_list(10), "chunked", then_close=False)
    code, got = _sink_call(srv.url(), ctx, 5)
    print(f"\n[chunked no terminator] {code} {len(got)}")
    assert code != "ok"
    srv.close()


def test_huge_content_length_short_body_too_large(pki, ctx):
    srv = serve_body(pki, b"{}", "content-length", declared=10 << 30)
    with pytest.raises(ListUnreadable) as e:
        read(srv.url(), ctx)
    assert e.value.code == "too-large"
    srv.close()


def test_artifact_size_cap_direct(pki, ctx):
    """The transport's max_bytes, as fetch uses it: exactly at the cap read, one over refused."""
    for n, want in ((300000, "ok"), (300001, "too-large")):
        for framing in ("content-length", "chunked", "close"):
            body = os.urandom(n)
            srv = serve_body(pki, body, framing)
            code, got = _sink_call(srv.url(), ctx, 10, max_bytes=300000)
            assert code == want, (n, framing, code)
            if want == "ok":
                assert got == body
            else:
                assert len(got) <= 300000
            srv.close()


# --------------------------------------------------------------------------- #
# 3. security after the rewrite
# --------------------------------------------------------------------------- #
class Plain:
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port, self.accepts = self.sock.getsockname()[1], 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.accepts += 1
            c.close()


@pytest.mark.parametrize("hop", [1, 3, 5])
@pytest.mark.parametrize("bad", ["http://127.0.0.1:{p}/x", "https://u:pw@127.0.0.1:{p}/x", "ftp://127.0.0.1:{p}/x",
                                 "file:///etc/passwd", "HTTP://127.0.0.1:{p}/x"])
def test_redirect_refused_before_connect_at_any_hop(pki, ctx, hop, bad):
    trap = Plain()
    target = bad.format(p=trap.port)

    def h(sv, s, p):
        i = int(p.strip("/h"))
        loc = sv.url(f"/h{i + 1}") if i + 1 < hop else target
        send(s, head(302, [("Location", loc), ("Content-Length", 0)]))
    srv = Srv(pki, h)
    code, _ = _sink_call(srv.url("/h0"), ctx, 5)
    time.sleep(0.1)
    assert code == "not-https", code
    assert trap.accepts == 0
    assert srv.accepts == hop
    srv.close()
    trap.sock.close()


@pytest.mark.parametrize("n,want", [(5, "ok"), (6, "redirect-limit")])
def test_exactly_five_redirects(pki, ctx, n, want):
    srv = chain(pki, n, lambda s: send(s, head(200, [("Content-Length", 2)]) + b"ok"))
    code, got = _sink_call(srv.url("/h0"), ctx, 5)
    assert code == want
    assert srv.accepts == min(n, 5) + 1, srv.accepts      # never a 7th request
    srv.close()


def test_default_context_refuses_test_ca_and_wrong_ca(pki, ctx):
    srv = serve_body(pki, good_list(), "content-length")
    for t in (pl.https_transport(), pl.https_transport(ssl_context=ssl.create_default_context(
            cafile=str(pki / "other.pem")))):
        with pytest.raises(ListUnreadable) as e:
            pl.read_list(ListSource("qa", srv.url()), transport=t)
        assert e.value.code == "unreachable"
        assert e.value.cause.startswith("SSLCertVerificationError: "), e.value.cause
        assert "unable to get local issuer certificate" in e.value.cause, e.value.cause   # unknown CA
    assert isinstance(read(srv.url(), ctx), pl.ParsedList)        # control
    srv.close()


def test_hostname_checked(pki, ctx):
    """Certificate is for IP 127.0.0.1; addressed as localhost it must be refused."""
    srv = serve_body(pki, good_list(), "content-length")
    with pytest.raises(ListUnreadable) as e:
        read(f"https://localhost:{srv.port}/l", ctx)
    assert e.value.code == "unreachable"
    assert e.value.cause.startswith("SSLCertVerificationError: "), e.value.cause
    assert "Hostname mismatch" in e.value.cause, e.value.cause
    srv.close()


def test_no_proxy_netrc_credentials_cookies(pki, ctx, monkeypatch, tmp_path):
    proxy = Plain()
    for v in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(v, f"http://user:secretpx@127.0.0.1:{proxy.port}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secrettoken")
    (tmp_path / ".netrc").write_text("default login me password secretnetrc\n")
    os.chmod(tmp_path / ".netrc", 0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NETRC", str(tmp_path / ".netrc"))

    def h(sv, s, p):
        if p == "/h0":
            send(s, head(302, [("Location", sv.url("/h1")), ("Set-Cookie", "sid=secretcookie; Path=/"),
                               ("Content-Length", 0)]))
        else:
            send(s, head(200, [("Content-Length", len(good_list()))]) + good_list())
    srv = Srv(pki, h)
    assert isinstance(read(srv.url("/h0"), ctx), pl.ParsedList)
    allh = b"".join(srv.heads).lower()
    for bad in (b"authorization", b"cookie", b"secret", b"ghp_"):
        assert bad not in allh, bad
    assert b"accept-encoding: identity" in allh
    assert proxy.accepts == 0
    srv.close()
    proxy.sock.close()


def test_short_content_length_body_what_callers_report(pki, ctx, tmp_path):
    """Content-Length 2000, the first 1000 bytes of a valid list then FIN: what do read_list and a download report?"""
    whole = b'{"list_version": 1, "plugins": [' + b" " * 1966 + b"]}"
    assert len(whole) == 2000 and isinstance(pl._parse_list(whole), tuple)
    srv = serve_body(pki, whole[:1000], "content-length", declared=2000)
    with pytest.raises(ListUnreadable) as e:
        read(srv.url(), ctx)
    print(f"\n[CL short, read_list] {e.value.code}: {e.value}")
    assert e.value.code == "unreachable", e.value      # not not-json: the server cut the body
    # the artifact path: _download with the real transport (fetch itself refuses a non-GitHub address)
    from compose_plugins.plugin_list import Entry, FetchRefused
    ent = Entry(**{f: None for f in Entry.__dataclass_fields__})
    object.__setattr__(ent, "artifact_url", srv.url("/a.whl"))
    object.__setattr__(ent, "sha256", pl.hashlib.sha256(whole).hexdigest())
    with pytest.raises(FetchRefused) as f:
        pl._download(ent, tmp_path, pl.https_transport(ssl_context=ctx))
    print(f"[CL short, download] {f.value.code}: {f.value}")
    assert f.value.code == "unreachable", f.value      # not a false sha-mismatch
    assert list(tmp_path.iterdir()) == []              # nothing staged
    srv.close()


def test_fifth_redirect_answer_itself_drips(pki, ctx, one_second):
    """Hops 1-4 redirect promptly; the 5th hop's own 302 headers drip one byte every 0.25 s."""
    def h(sv, s, p):
        i = int(p.strip("/h"))
        msg = head(302, [("Location", sv.url(f"/h{i + 1}")), ("X-Pad", "p" * 60), ("Content-Length", 0)])
        if i == 4:
            drip(s, msg)
        else:
            send(s, msg)
    srv = Srv(pki, h)
    res, el = timed(lambda: read(srv.url("/h0"), ctx))
    assert_timeout(res, el, "5th redirect's own headers drip")
    assert srv.accepts == 5
    srv.close()


def test_index_pages_behind_multi_address_blackhole(ctx, one_second, monkeypatch, tmp_path):
    """User-visible effect: two index requests at once, one source whose host resolves to 4 black-holed
    addresses. REQ-PLIST-PAGE-MISSING: the index waits at most LIST_TIMEOUT_S per uncached source."""
    from v02_helpers import wsgi
    from wave2_helpers import make
    from compose_plugins.web import make_app
    if not _blackhole_reaches():
        pytest.skip("no black hole here")
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: (
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"192.0.2.{i}", port)) for i in (1, 2, 3, 4)]
        if host == "many.qa.invalid" else real(host, port, *a, **k)))
    host, pm = make(tmp_path, auth=lambda env: env.get("_ident"))
    app = make_app(pm, list_sources=(ListSource("dropped", "https://many.qa.invalid/plugins.json"),),
                   list_transport=pl.https_transport(ssl_context=ctx))
    times = []

    def one():
        t = time.monotonic()
        st, _, page = wsgi(app, "/pm", "/")
        times.append((round(time.monotonic() - t, 2), st, "pm-list-missing" in page))
    th = [threading.Thread(target=one) for _ in range(2)]
    [x.start() for x in th]
    [x.join() for x in th]
    print(f"\n[two index requests, 4 black-holed addresses] {times}")
    assert all(t < 2.5 for t, _, _ in times), times


def test_timer_threads_do_not_outlive_a_long_deadline(pki, ctx):
    """Negative control for the timer leak check: with a 30 s deadline, a timer that is not cancelled would
    still be alive right after the call. 20 prompt calls; thread count back to baseline within 1 s."""
    srv = serve_body(pki, b"ok", "content-length")
    _sink_call(srv.url(), ctx, 30)
    time.sleep(0.3)
    t0 = threading.active_count()
    for _ in range(20):
        assert _sink_call(srv.url(), ctx, 30) == ("ok", b"ok")
    t1 = settle(t0, wait=1.0)
    print(f"\n[20 calls, 30 s deadline] threads {t0} -> {t1}")
    assert t1 <= t0 + 1, (t0, t1)
    srv.close()
