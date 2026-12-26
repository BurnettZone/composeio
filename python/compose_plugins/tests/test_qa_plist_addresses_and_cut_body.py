"""Connecting to a name of several addresses within the one deadline, and a body cut short.
Server and CA helpers come from test_qa_plist_transport_limits.py."""
from __future__ import annotations

import gc, os, socket, ssl, threading, time

import pytest

from compose_plugins import plugin_list as pl
from compose_plugins.plugin_list import FetchRefused, ListSource, ListUnreadable, TransportError
from test_qa_plist_transport_limits import Srv, close_servers, ctx, pki, head, send, good_list  # noqa: F401

REAL = socket.getaddrinfo
HOLE = lambda i: (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"192.0.2.{i}", 443))


def _drops() -> bool:
    s = socket.socket(); s.settimeout(0.5)
    try:
        s.connect(("192.0.2.1", 443))
    except TimeoutError:
        return True
    except OSError:
        return False
    finally:
        s.close()
    return False


needs_hole = pytest.mark.skipif(not _drops(), reason="192.0.2.1 does not drop here")


def names(monkeypatch, table, delay=0.0):
    def fake(h, p, *a, **k):
        if h in table:
            time.sleep(delay)
            v = table[h]
            if isinstance(v, BaseException):
                raise v
            return [(f, t, pr, c, (x[0], p, *x[2:])) for f, t, pr, c, x in v]
        return REAL(h, p, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)


def good(port):
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))


def call(url, ctx, limit=1.0, hops=5, cap=10**6):
    got = bytearray()
    t = time.monotonic()
    try:
        pl.https_transport(ssl_context=ctx)(url, sink=got.extend, max_bytes=cap, timeout_s=limit, max_redirects=hops)
        code = "ok"
    except TransportError as e:
        code = e.code
    return code, time.monotonic() - t, bytes(got)


def prompt_server(pki, body=b"hi"):
    return Srv(pki, lambda s, c, p: send(c, head(200, [("Content-Length", str(len(body)))]) + body))


# ------------------------------------------------------------------ several addresses
@needs_hole
@pytest.mark.parametrize("n", [2, 3, 8])
def test_all_black_holed(monkeypatch, ctx, n):
    names(monkeypatch, {"127.0.0.1x.invalid": [HOLE(i) for i in range(1, n + 1)]})
    code, t, _ = call("https://127.0.0.1x.invalid/l", ctx)
    print(f"\n  {n} black holes: {code} {t:.3f}s")
    assert code == "timeout" and t < 1.5


@needs_hole
def test_first_black_holes_second_good(monkeypatch, pki, ctx):
    """The stated limit: the call ends at the deadline, in timeout."""
    s = prompt_server(pki)
    real_name = "two.invalid"
    names(monkeypatch, {real_name: [HOLE(1), good(s.port)]})
    code, t, _ = call(f"https://{real_name}:{s.port}/l", ctx)
    print(f"\n  hole+good: {code} {t:.3f}s")
    assert code == "timeout" and t < 1.5


@needs_hole
def test_redirect_then_black_holes_share_the_deadline(monkeypatch, pki, ctx):
    def h(srv, c, path):
        time.sleep(0.6)
        send(c, head(302, [("Location", "https://hole.invalid/x"), ("Content-Length", "0")]))
    s = Srv(pki, h)
    names(monkeypatch, {"hole.invalid": [HOLE(i) for i in range(1, 9)]})
    code, t, _ = call(s.url(), ctx)
    print(f"\n  0.6s redirect then 8 holes: {code} {t:.3f}s")
    assert code == "timeout" and t < 1.5


@needs_hole
def test_fetch_kind_limit(monkeypatch, ctx):
    names(monkeypatch, {"hole.invalid": [HOLE(i) for i in range(1, 5)]})
    monkeypatch.setattr(pl, "FETCH_TIMEOUT_S", 1)
    t = time.monotonic()
    with pytest.raises(FetchRefused) as e:
        pl._transfer(pl.https_transport(ssl_context=ctx), "https://hole.invalid/a.whl", lambda b: None, "artifact")
    assert e.value.code == "timeout" and time.monotonic() - t < 1.5



def test_refused_then_good(monkeypatch, pki, ctx):
    s = prompt_server(pki)
    dead = socket.socket(); dead.bind(("127.0.0.1", 0)); dport = dead.getsockname()[1]; dead.close()
    def fake(h, p, *a, **k):
        if h == "127.0.0.1":
            return [good(dport), good(s.port)]
        return REAL(h, p, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert call(s.url(), ctx)[0] == "ok"


def test_unusable_first_family_falls_through(monkeypatch, pki, ctx):
    """An address whose socket() itself fails (e.g. a family the kernel lacks) is skipped,
    as socket.create_connection does."""
    s = prompt_server(pki)
    bad = (250, socket.SOCK_STREAM, 0, "", ("x", 0))
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k:
                        [bad, good(s.port)] if h == "127.0.0.1" else REAL(h, p, *a, **k))
    code, t, got = call(s.url(), ctx)
    print(f"\n  unusable family first: {code}")
    assert code == "ok" and got == b"hi"


def test_empty_and_failed_resolution(monkeypatch, ctx):
    names(monkeypatch, {"none.invalid": [], "gai.invalid": socket.gaierror(8, "no name")})
    assert call("https://none.invalid/l", ctx)[0] == "unreachable"
    assert call("https://gai.invalid/l", ctx)[0] == "unreachable"


def test_slow_resolution_spends_the_deadline_and_no_connect(monkeypatch, pki, ctx):
    s = prompt_server(pki)
    names(monkeypatch, {"slow.invalid": [good(s.port)]}, delay=1.2)
    code, t, _ = call(f"https://slow.invalid:{s.port}/l", ctx)
    assert code == "timeout" and s.accepts == 0 and t < 1.6


@needs_hole
def test_no_fd_or_thread_leak_on_failed_addresses(monkeypatch, ctx):
    names(monkeypatch, {"hole.invalid": [HOLE(1), HOLE(2), HOLE(3)]})
    fds = lambda: len(os.listdir("/dev/fd"))
    gc.collect(); f0, th0 = fds(), threading.active_count()
    for _ in range(30):
        assert call("https://hole.invalid/l", ctx, limit=0.1)[0] == "timeout"
    time.sleep(0.3); gc.collect()
    print(f"\n  fds {f0}->{fds()} threads {th0}->{threading.active_count()}")
    assert fds() <= f0 + 1 and threading.active_count() <= th0


# ------------------------------------------------------------------ a cut body
BODY = good_list()


def cut_server(pki, declared, sent, mode="fin"):
    def h(srv, c, path):
        send(c, head(200, [("Content-Length", str(declared))]) + sent)
        time.sleep(0.05)
        if mode == "notify":
            try:
                c.unwrap()
            except (OSError, ssl.SSLError):
                pass
        elif mode == "rst":
            import struct
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            c.close()
    return Srv(pki, h)


CUTS = {
    "nothing-sent": (len(BODY), b""),
    "half": (len(BODY), BODY[:len(BODY) // 2]),
    "one-short": (len(BODY), BODY[:-1]),
    "whole-json-one-owed": (len(BODY) + 1, BODY),
    "whole-json-many-owed": (len(BODY) + 5000, BODY),
    "large-cut": (300000, good_list(200000)),
}


@pytest.mark.parametrize("mode", ["fin", "notify", "rst"])
@pytest.mark.parametrize("case", list(CUTS))
def test_cut_body_is_unreachable(pki, ctx, case, mode):
    declared, sent = CUTS[case]
    s = cut_server(pki, declared, sent, mode)
    with pytest.raises(ListUnreadable) as e:
        pl.read_list(ListSource("qa", s.url()), transport=pl.https_transport(ssl_context=ctx))
    assert e.value.code == "unreachable", str(e.value)


@pytest.mark.parametrize("declared,sent", [(len(BODY), BODY), (len(BODY), BODY + b"junk")])
def test_control_whole_body(pki, ctx, declared, sent):
    s = cut_server(pki, declared, sent)
    r = pl.read_list(ListSource("qa", s.url()), transport=pl.https_transport(ssl_context=ctx))
    assert r.items == ()


def test_control_zero_length(pki, ctx):
    s = cut_server(pki, 0, b"")
    assert call(s.url(), ctx)[0::2] == ("ok", b"")


def test_control_redirect_with_short_body_followed(pki, ctx):
    t = prompt_server(pki)
    s = Srv(pki, lambda srv, c, p: send(c, head(302, [("Location", t.url()), ("Content-Length", "99")]) + b"x"))
    assert call(s.url(), ctx)[0] == "ok"


def test_short_body_still_owed_at_deadline_is_timeout(pki, ctx):
    def h(srv, c, path):
        send(c, head(200, [("Content-Length", "100")]) + b"abc")
        time.sleep(5)
    s = Srv(pki, h)
    code, t, _ = call(s.url(), ctx)
    assert code == "timeout" and t < 1.5


@pytest.mark.parametrize("tail", [b"5\r\nhel", b"5\r\nhello\r\n", b""])
def test_cut_chunked_unreachable(pki, ctx, tail):
    s = Srv(pki, lambda srv, c, p: send(c, head(200, [("Transfer-Encoding", "chunked")]) + tail))
    assert call(s.url(), ctx)[0] == "unreachable"


def test_cached_failure_then_recovery_on_page_read(pki, ctx):
    """A cut read is a failure, and the next call to a whole server works."""
    s = cut_server(pki, len(BODY) + 3, BODY)
    assert call(s.url(), ctx)[0] == "unreachable"
    assert call(prompt_server(pki).url(), ctx)[0] == "ok"


@pytest.mark.parametrize("extra,want", [(1, "unreachable"), (0, "ok")])
def test_download_every_pinned_byte_but_length_owed(pki, ctx, tmp_path, extra, want):
    """All the pinned bytes arrive but the server declared more: never staged as whole. extra=0 is the control."""
    blob = os.urandom(70000)
    s = cut_server(pki, len(blob) + extra, blob)
    ent = pl.Entry(**{f: None for f in pl.Entry.__dataclass_fields__})
    object.__setattr__(ent, "artifact_url", s.url("/a.whl"))
    object.__setattr__(ent, "sha256", pl.hashlib.sha256(blob).hexdigest())
    try:
        pl._download(ent, tmp_path, pl.https_transport(ssl_context=ctx))
        got = "ok"
    except FetchRefused as e:
        got = e.code
    left = sorted(p.name for p in tmp_path.iterdir())
    print(f"\n  owed {extra}: {got} files={left}")
    assert got == want and (extra == 0 or left == [])
