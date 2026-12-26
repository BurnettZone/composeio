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


# REQ-PLIST-TRANSPORT: the deadline covers connect, TLS, headers and body, so it runs from
# the CALL. The tests at the deadline therefore time the server's bytes from the call's start
# (the client's clock, read in this same process), never from when the server begins to answer:
# a time counted from the handler leaves out connect, TLS and the request, and a margin left
# after them measures the machine (with 0.15 s added to each connect, such a test timed out every call).
# Every connect attempt is also slowed (slow_connect), so setup is a real part of the budget.
@pytest.fixture
def slow_connect(monkeypatch):
    """``slow_connect(s)``: each connect attempt of the transport waits ``s`` first, inside the
    deadline (a slow runner's connect). Returns ``s``."""
    real = pl._Deadline.connect

    def slowed(seconds):
        def connect(self, address, timeout, source_address=None):
            time.sleep(seconds)
            return real(self, address, timeout, source_address)
        monkeypatch.setattr(pl._Deadline, "connect", connect)
        return seconds
    return slowed


class _Calls:
    """One record per call, keyed by the request path ``/c<n>``: when the call began, when the
    server's handler began, and when its last byte was sent, all on time.monotonic()."""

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


@pytest.mark.parametrize("framing", ["content-length", "close", "chunked"])
def test_sweep_around_deadline(pki, ctx, slow_connect, framing):
    """The server sends a 256 KiB body in two halves: the second at d s after the call began,
    for d around the deadline (0.5 s), with each connect taking 0.15 s of it.
    Every outcome must be ('ok', the whole body) or ('timeout', anything); never ok with a short body."""
    connect_s = slow_connect(0.15)
    body = os.urandom(256 * 1024)
    calls = _Calls()

    def h(sv, s, p):
        r = calls.of(p)
        r["handler"] = time.monotonic()
        half = len(body) // 2
        if framing == "content-length":
            send(s, head(200, [("Content-Length", len(body))]) + body[:half])
            calls.until(r, r["d"])
            send(s, body[half:])
        elif framing == "chunked":
            send(s, head(200, [("Transfer-Encoding", "chunked")]) + f"{half:x}\r\n".encode() + body[:half] + b"\r\n")
            calls.until(r, r["d"])
            rest = body[half:]
            send(s, f"{len(rest):x}\r\n".encode() + rest + b"\r\n0\r\n\r\n")
        else:
            send(s, head(200) + body[:half])
            calls.until(r, r["d"])
            send(s, body[half:])
    srv = Srv(pki, h)
    outcomes = {}
    for i in range(0, 41):
        d = 0.30 + i * 0.01           # 0.30 .. 0.70 s from the call's start, against a 0.5 s deadline
        n = calls.begin(i, d=d)
        code, got = _sink_call(srv.url(f"/c{n}"), ctx, 0.5)
        if code == "ok":
            assert got == body, f"short body taken as whole at d={d}: {len(got)}"
        else:
            assert code == "timeout", (d, code)
        outcomes[round(d, 2)] = code
    print(f"\n[sweep {framing}] " + " ".join(f"{d}:{c[0]}" for d, c in outcomes.items()))
    # the slowed connect was inside what this test counts (the instrument's own control)
    assert calls.rec[0]["handler"] - calls.rec[0]["t0"] >= connect_s
    # sanity: well before the deadline it is read; well after it is a timeout
    assert outcomes[0.3] == "ok" and outcomes[0.7] == "timeout"
    srv.close()


def test_completes_just_before_deadline_never_timeout(pki, ctx, slow_connect):
    """The last byte of a body is sent 0.85 s after the call began, against a 1.0 s deadline,
    with every connect taking 0.3 s of it: 30 runs, always ok and whole. The same body with its
    last byte sent at 1.15 s: 10 runs, always timeout, within the limit plus 1 s. Times count
    from the call's start, the point the deadline runs from (REQ-PLIST-TRANSPORT)."""
    connect_s = slow_connect(0.3)
    body = os.urandom(64 * 1024)
    calls = _Calls()

    def h(sv, s, p):
        r = calls.of(p)
        r["handler"] = time.monotonic()
        send(s, head(200, [("Content-Length", len(body))]) + body[:-1])
        calls.until(r, r["last_at"])
        r["sent"] = time.monotonic() - r["t0"]
        send(s, body[-1:])
    srv = Srv(pki, h)
    in_time, late = [], []
    for n in range(40):
        last_at = 0.85 if n < 30 else 1.15
        calls.begin(n, last_at=last_at)
        t = time.monotonic()
        code, got = _sink_call(srv.url(f"/c{n}"), ctx, 1.0)
        (in_time if n < 30 else late).append((n, code, len(got), time.monotonic() - t))
    srv.close()
    # the test's own preconditions: the slowed connect was inside what it counts, and every
    # in-time last byte really left the server in time (a sleep that overran is not a code fault)
    setup = [calls.rec[n]["handler"] - calls.rec[n]["t0"] for n, *_ in in_time]
    assert min(setup) >= connect_s, setup
    sent = [calls.rec[n].get("sent") for n, *_ in in_time]
    assert all(x is not None and x < 0.95 for x in sent), sent
    bad = [(code, size) for _, code, size, _ in in_time if code != "ok" or size != len(body)]
    print(f"\n[last byte at 0.85 of 1.0 s, 0.3 s connect, 30 runs] setup max={max(setup):.3f} "
          f"last byte sent max={max(sent):.3f} bad={bad}")
    assert not bad
    not_timeout = [(code, size) for _, code, size, _ in late if code != "timeout"]
    slow = [round(el, 3) for *_, el in late if el >= 2.0]
    print(f"[last byte at 1.15 of 1.0 s, 10 runs] not timeout={not_timeout} over 2 s={slow}")
    assert not not_timeout, "a body whose last byte came after the deadline was taken"
    assert not slow, slow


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
