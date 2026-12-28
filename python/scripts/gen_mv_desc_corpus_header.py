#!/usr/bin/env python3
"""
gen_mv_desc_corpus_header.py -- stream descriptions and addresses, with Python's answer, baked for the firmware test.

The camera picture logic of a device (cyd/src/mv_core.cpp, net_url.cpp) reads the stream description of ComposeIO spec
108 and chooses the variant it plays.  Python is the other end: composeio.media parses a description and chooses a
variant, and the media_view widget decides which addresses it may use (address_allowed, parse_http_url).  So the oracle
here is that Python code, run over more than a thousand descriptions: every rule of the parser broken once, the edges of every
number, other orders of keys, escapes, repeated keys, variants beside each other, addresses, and texts round the 1024
byte limit.  For each one the header holds the word Python gives (ok, stopped, unsupported, gone, bad) and the variant it
chooses, and cyd/src/mv_core_corpus_selftest.cpp (env:native_mv_core) must give the same.

Where the firmware is meant to differ, the case carries an exception, and its reason is in EXCEPTIONS below.

REGENERATE after any change to the cases or to composeio.media:
    python3 python/scripts/gen_mv_desc_corpus_header.py
(python/tests/test_wire_codes_firmware_parity.py fails if you forget.)  The header is the output of the Python on this
machine: a Python whose urllib reads URLs differently could give another one.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import os
import random
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [os.path.join(REPO, "python"), os.path.join(REPO, "python", "composebus")]

from composeio import media  # noqa: E402
from composeio.render.widgets import media_view as mv  # noqa: E402

OUT = os.path.join(REPO, "cyd", "test", "mv_desc_corpus_generated.h")
SEED = 20261227
MAX_TEXT = 1024

#: The envelopes of the cases: (max_width, max_height, max_frame_bytes (0: the ceiling), http built, bus built)
ENVS = [(360, 360, 48000, True, False), (1024, 1024, 0, True, False), (1280, 1024, 0, True, True), (640, 480, 65536, False, True)]

#: Where the firmware differs from Python on purpose, and why.  A case carries the number of its reason.
EXCEPTIONS = [
    "",
    "the text is over 1024 bytes: the board takes at most the room of its bus event, Python up to 4096 bytes",
    "a repeated key the reader cannot hold whole (more than 95 bytes decoded) is compared by its spelling, so under a foreign schema a "
    "repeat spelled two ways is not seen (the board does not read the keys there; under its own schema an unknown key is refused anyway)",
]
EX_SIZE = 1
EX_LONG_KEY = 2
LONG_KEY_BYTES = 96   # a key of this many decoded bytes or more (more than 95) does not fit the board's buffers (96 bytes with the terminator)


class Raw(str):
    """Text put into the JSON as it is."""


def ip(a: int, b: int, c: int, d: int) -> str:
    return ".".join(str(x) for x in (a, b, c, d))


def q(text: str) -> str:
    """A text written with ~ for each dot of a private address: no whole address stands in this file."""
    return text.replace("~", ".")


HOME = ip(192, 168, 7, 20)
DROP = object()


def dump(obj) -> str:
    """Compact JSON of obj; a Raw is written as it is, a DROP is left out of its object."""
    if isinstance(obj, Raw):
        return str(obj)
    if isinstance(obj, dict):
        return "{" + ",".join(dump(k) + ":" + dump(v) for k, v in obj.items() if v is not DROP) + "}"
    if isinstance(obj, list):
        return "[" + ",".join(dump(v) for v in obj) + "]"
    return json.dumps(obj, ensure_ascii=False, allow_nan=True)


def variant(**kw) -> dict:
    out = {"id": "a", "codec": "jpeg", "width": 360, "height": 360, "max_fps": 12, "max_frame_bytes": 40000,
           "transport": {"kind": "http-mjpeg", "url": f"http://{HOME}:8090/f.mjpg"}}
    out.update(kw)
    return out


def with_url(url, **kw) -> dict:
    return variant(transport={"kind": "http-mjpeg", "url": url}, **kw)


def bus_variant(lane="cam", **kw) -> dict:
    return variant(transport={"kind": "bus", "lane": lane}, **kw)


def desc(variants=None, **kw) -> dict:
    out = {"schema": "composeio.media/1", "live": True, "variants": [variant()] if variants is None else variants,
           "updated_at": 1798148400.0}
    out.update(kw)
    return out


# ---------------------------------------------------------------- Python's answer

@dataclasses.dataclass
class Answer:
    word: str
    chosen: object = None            # a media.MediaVariant
    parsed: object = None            # (host, port, path) of an http variant


def _is_gone(raw: bytes) -> bool:
    """The widget's own reading of "no description": empty, null or {}, with the four JSON white-space characters
    (space, tab, carriage return, line feed) round it and inside the braces, and no others."""
    return mv._is_gone(raw)


def _widget_filter(variants, env):
    """The variants the widget may play: an http-mjpeg address it accepts (a numeric host in the home ranges, or a
    .local name), the bus ones as they are; the others are dropped before the choice."""
    keep, parsed = [], {}
    for v in variants:
        if v.transport.kind != "http-mjpeg":
            keep.append(v)
            continue
        found = mv.parse_http_url(v.transport.url)
        if found is None or (mv._NUMERIC.fullmatch(found[0]) and not mv.address_allowed(found[0])):
            continue
        keep.append(v)
        parsed[v.id] = found
    return keep, parsed


def python_answer(raw: bytes, env) -> Answer:
    if _is_gone(raw):
        return Answer("gone")
    try:
        d = media.MediaDescriptor.parse(raw)
    except media.MediaDescriptorError as exc:
        return Answer("unsupported" if exc.rule == "schema" else "bad")
    keep, parsed = _widget_filter(d.variants, env)
    transports = {k for k, on in (("http-mjpeg", env[3]), ("bus", env[4])) if on}
    envelope = media.Envelope({"jpeg"}, env[0], env[1], 240, env[2] or 16777216, transports)
    choice = media.choose_variant(dataclasses.replace(d, variants=tuple(keep)), envelope)
    if choice.variant is None:
        return Answer("unsupported")
    return Answer("ok" if d.live else "stopped", choice.variant, parsed.get(choice.variant.id))


def expectation(raw: bytes, answer: Answer) -> tuple:
    """(word the firmware must give, exception number)."""
    if len(raw) > MAX_TEXT:
        return "unsupported", EX_SIZE
    other = _without_long_key_repeat(raw)
    if other is not None and other.word != answer.word:
        return other.word, EX_LONG_KEY
    return answer.word, 0


def classify(raw: bytes, answer: Answer, board_word: str) -> str:
    """How the board's word differs from Python's, decided by the INPUT alone (not by a list of cases): "agree"; "size" (the text is over
    1024 bytes and the board says unsupported); "long-key" (the text repeats a key of more than 95 decoded bytes spelled another way, and
    the board says what Python says of the text with that second key made another key); anything else is "unexplained" and a failure."""
    if board_word == answer.word:
        return "agree"
    expected, reason = expectation(raw, answer)
    if board_word == expected and reason == EX_SIZE:
        return "size"
    if board_word == expected and reason == EX_LONG_KEY:
        return "long-key"
    return "unexplained"


_JSON_WHITE = " \t\r\n"


def _json_tokens(s: str):
    """(character, start, end, value) of every structural character and string of the JSON text s; value is the decoded string."""
    i = 0
    while i < len(s):
        c = s[i]
        if c == '"':
            try:
                value, end = json.decoder.scanstring(s, i + 1)
            except json.JSONDecodeError:
                return
            yield c, i, end, value
            i = end
            continue
        if c in "{}[],:":
            yield c, i, i + 1, None
        elif c not in _JSON_WHITE:
            while i < len(s) and s[i] not in _JSON_WHITE + ',:]}"':
                i += 1
            continue
        i += 1


def _is_unseen_repeat(keys: dict, value: str, spelled: str) -> bool:
    """Is this key one that the board does not see as a repeat?  It is when the key is of LONG_KEY_BYTES or more, an earlier key of the object
    decodes to the same text, and none of them is spelled as this one is (the board compares such a key by its spelling).  Remembers the spelling."""
    seen = keys.setdefault(value, set())
    unseen = len(value.encode("utf-8", "surrogatepass")) >= LONG_KEY_BYTES and bool(seen) and spelled not in seen
    seen.add(spelled)
    return unseen


def _long_key_step(stack: list, token: tuple, s: str):
    """One token of the text; (start, end) of a long key that the board does not see as a repeat, or None.  An open object is [keys, expecting a key]."""
    c, start, end, value = token
    top = stack[-1] if stack else None
    if c == "{":
        stack.append([{}, True])
    elif c == "[":
        stack.append(None)
    elif c in "}]" and stack:
        stack.pop()
    elif c in ",:" and top is not None:
        top[1] = c == ","
    elif c == '"' and top is not None and top[1] and _is_unseen_repeat(top[0], value, s[start:end]):
        return start, end
    return None


def _long_key_repeats(raw: bytes) -> list:
    """The places (start, end) of every key of LONG_KEY_BYTES or more that an object repeats and the board does not see as a repeat."""
    try:
        s = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []
    stack: list = []
    found = []
    for token in _json_tokens(s):
        place = _long_key_step(stack, token, s)
        if place:
            found.append(place)
    return found


def _without_long_key_repeat(raw: bytes):
    """What the board says about a text whose repeats include long keys it does not see: Python's answer to the text with each of those keys made
    another key (they are not compared, so they are not seen as repeated).  None when the text has no such key."""
    found = _long_key_repeats(raw)
    if not found:
        return None
    s = raw.decode("utf-8")
    for n, (_, end) in reversed(list(enumerate(found))):
        s = s[:end - 1] + "Z%d" % n + s[end - 1:]
    return python_answer(s.encode("utf-8"), ENVS[0])


# ---------------------------------------------------------------- the cases

Case = tuple   # (label, raw bytes, envelope number)


def case(label: str, text, env: int = 0) -> Case:
    return (label, text if isinstance(text, bytes) else text.encode("utf-8", "surrogatepass"), env)


def cases_good() -> list:
    golden = ('{"schema":"composeio.media/1","live":true,"variants":[{"id":"v640","codec":"jpeg","width":640,"height":480,'
              '"max_fps":30,"max_frame_bytes":65536,"transport":{"kind":"bus","lane":"camera"}},{"id":"mjpeg","codec":"jpeg",'
              '"width":1280,"height":720,"max_fps":15,"max_frame_bytes":262144,"transport":{"kind":"http-mjpeg",'
              '"url":"http://porch-cam.local:8080/stream.mjpg"}}],"updated_at":1798148400.0}')
    out = [case(f"golden env {e}", golden, e) for e in range(4)]
    out += [case(f"plain env {e}", dump(desc()), e) for e in range(4)]
    out += [case(f"stopped env {e}", dump(desc([variant(), bus_variant(id="b", width=200, height=200)], live=False)), e) for e in range(4)]
    out.append(case("stopped, nothing fits", dump(desc([variant(width=999)], live=False))))
    out.append(case("local name", dump(desc([with_url("http://cam-1.local/x?a=1")]))))
    out.append(case("both kinds", dump(desc([variant(id="h", width=100, height=100), bus_variant(id="b", width=200, height=200)])), 2))
    return out


def cases_top_keys() -> list:
    out = []
    for key in ("schema", "live", "variants", "updated_at"):
        out.append(case(f"missing {key}", dump(desc(**{key: DROP}))))
    out.append(case("unknown top key", dump(desc(password="x"))))
    out.append(case("unknown top key null", dump(desc(extra=None))))
    for value in ("1", "0", '"true"', "null", "[]", "{}", "True"):
        out.append(case(f"live {value}", dump(desc(live=Raw(value)))))
    for value in ("-1", '"1"', "null", "true", "[]", "NaN", "Infinity", "-Infinity", "1e999", "1e308", "1e-999", "0", "-0", "-0.0",
                  "-1e-9", "123456789012345678901234567890", "1" + "0" * 400, "1.7976931348623157e308", "1.7976931348623159e308"):
        out.append(case(f"updated_at {value[:30]}", dump(desc(updated_at=Raw(value)))))
    for value in ("[]", "{}", "null", "5", '"x"', "true"):
        out.append(case(f"variants {value}", dump(desc(variants=Raw(value)))))
    out.append(case("no variants", dump(desc([]))))
    return out


def cases_numbers() -> list:
    out = []
    ints = ("0", "1", "2", "16384", "16385", "-1", "-0", "1.0", "1e2", "3.6e2", "360.0", "0360", "+5", ".5", "5.", "true", '"360"',
            "null", "[]", "99999999999999999999", "1e999", "NaN", "Infinity")
    for key in ("width", "height"):
        for value in ints:
            out.append(case(f"{key} {value}", dump(desc([variant(**{key: Raw(value)})])), 2))
    for value in ints + ("16777216", "16777217", "40000", "48000", "48001"):
        out.append(case(f"max_frame_bytes {value}", dump(desc([variant(max_frame_bytes=Raw(value))])), 1))
    for value in ("0", "0.0", "-0.0", "1e-300", "0.001", "1", "12.5", "239.99999999999997", "240", "240.0", "240.00000000000003",
                  "241", "1e2", "1E2", "1e999", "-1", "NaN", "Infinity", "-Infinity", '"12"', "true", "null", "[]", "1" + "0" * 300):
        out.append(case(f"max_fps {value[:30]}", dump(desc([variant(max_fps=Raw(value))]))))
    for value in ("-", "--1", "1e", "1e+", "1.e2", "0x10", "1_0", "١٢", "00", "01", "1 2", "1,2"):
        out.append(case(f"number syntax {value}", dump(desc([variant(width=Raw(value))]))))
    return out


def cases_strings() -> list:
    out = []
    for key in ("id", "codec"):
        for value in ('""', '"a"', '"A"', '"1a"', '"_a"', '"a-b"', '"a_b2"', '"%s"' % ("a" * 32), '"%s"' % ("a" * 33), "5", "null",
                      "true", '"jpeg "', '"h264"', '"png"', '"JPEG"', '"jp\\u0065g"', '"a\\u0000"', '"a\\n"', '"\\u00e9"'):
            out.append(case(f"{key} {value[:20]}", dump(desc([variant(**{key: Raw(value)})]))))
    for value in ('"a"', '"jpeg"', '"h264"'):
        out.append(case(f"h264 beside jpeg {value}", dump(desc([variant(id="h", codec="h264", width=999, height=999, max_frame_bytes=1), variant(id="j")])), 1))
    return out


def cases_transport() -> list:
    out = []
    good_url = f"http://{HOME}/f"
    shapes = [
        ("kind only", {"kind": "http-mjpeg"}), ("no kind", {"url": good_url}), ("kind ftp", {"kind": "ftp", "url": "ftp://h/x"}),
        ("kind HTTP-MJPEG", {"kind": "HTTP-MJPEG", "url": good_url}), ("kind null", {"kind": None, "url": good_url}),
        ("bus no lane", {"kind": "bus"}), ("bus lane", {"kind": "bus", "lane": "cam"}), ("bus lane Cam", {"kind": "bus", "lane": "Cam"}),
        ("bus lane 32", {"kind": "bus", "lane": "c" * 32}), ("bus lane 33", {"kind": "bus", "lane": "c" * 33}),
        ("bus lane empty", {"kind": "bus", "lane": ""}), ("bus lane 5", {"kind": "bus", "lane": 5}),
        ("bus url", {"kind": "bus", "lane": "cam", "url": good_url}), ("http lane", {"kind": "http-mjpeg", "url": good_url, "lane": "cam"}),
        ("http broker", {"kind": "http-mjpeg", "url": good_url, "broker": "h:1"}),
        ("bus extra", {"kind": "bus", "lane": "cam", "x": 1}), ("transport list", [1]), ("transport null", None), ("transport string", "bus"),
        ("rtsp ok", {"kind": "rtsp", "url": "rtsp://cam.local/r"}), ("rtsps ok", {"kind": "rtsp", "url": q("rtsps://10~1~2~3:554/r?x=1")}),
        ("rtsp http scheme", {"kind": "rtsp", "url": good_url}), ("http rtsp scheme", {"kind": "http-mjpeg", "url": "rtsp://cam.local/r"}),
        ("rtsp url missing", {"kind": "rtsp"}), ("empty transport", {}),
    ]
    for label, shape in shapes:
        out.append(case("transport " + label, dump(desc([variant(transport=shape)])), 2))
        out.append(case("transport beside good " + label, dump(desc([variant(id="g"), variant(id="b", transport=shape)])), 2))
    for broker in ("h", "h:1", "h:65535", "h:0", "h:65536", "h:123456", "h:", ":1", "u@h", "h:1:2", "a.b-c.local:1883", "h_x", "h" * 253,
                   "h" * 254, "é", "h:١", q("10~0~0~1:1883"), "[::1]:1883", ""):
        out.append(case(f"broker {broker[:20]}", dump(desc([variant(transport={"kind": "bus", "lane": "cam", "broker": broker})])), 2))
    out.append(case("broker number", dump(desc([variant(transport={"kind": "bus", "lane": "cam", "broker": 5})])), 2))
    return out


def url_cases() -> list:
    """(label, url) of http-mjpeg variants: addresses, ports, paths, query keys."""
    r = [ip(127, 0, 0, 1), ip(127, 255, 255, 255), ip(126, 0, 0, 1), ip(10, 0, 0, 0), ip(10, 255, 255, 255), ip(9, 1, 1, 1), ip(11, 1, 1, 1),
         ip(172, 15, 1, 1), ip(172, 16, 0, 1), ip(172, 31, 255, 255), ip(172, 32, 0, 1), ip(192, 167, 1, 1), ip(192, 168, 0, 0),
         ip(192, 168, 255, 255), ip(192, 169, 1, 1), ip(169, 253, 1, 1), ip(169, 254, 0, 0), ip(169, 254, 255, 255), ip(169, 255, 1, 1),
         ip(8, 8, 8, 8), ip(0, 0, 0, 0), ip(255, 255, 255, 255), ip(224, 0, 0, 1), ip(192, 0, 2, 5), ip(100, 64, 0, 1),
         "010.1.2.3", q("10~01~2~3"), q("10~1~2~03"), q("10~1~2~256"), q("10~1~2~999"), q("10~1~2"), q("10~1~2~3~4"), q("10~1~2~"), "10..2.3", "0x7f.0.0.1",
         "167838211", q("10~1~2~+3"), q("10~1~2~3 "), q(" 10~1~2~3"), "1٠.1.2.3", "cam.local", "CAM.local", "cam.LOCAL", "cam.Local", "local", ".local",
         "a.local", "a..local", "-a.local", "a-.local", "a_b.local", "1.2.3.4.local", "a" * 63 + ".local", "a" * 64 + ".local",
         ".".join(["a" * 60] * 4) + ".local", "cam.local.", "cam.example", "localhost", "cam", "é.local", "cam.local%41", "user@cam.local", "[::1]",
         "[fe80::1%25eth0]", "[fe80::1%eth0]", "[::1", "::1]", "[1.2.3.4]", "[v1.x]", "[v.x]", "[vx.y]", "[]", "[::1]x", "x[::1]", "[1:2:3:4:5:6:7:8]",
         "[1:2:3:4:5:6:7:8:9]", "[::]", "[1::]", "[1::2::3]", "[:1::]", "[::ffff:1.2.3.4]", "[::ffff:01.2.3.4]", "[12345::]", "[g::]", "[fe80::1%]",
         "[fe80::1%a%b]", "[1:2:3:4:5:6:7::]", "[::1:2:3:4:5:6:7]", "[1:2:3:4:5:6::7:8]", "[a:b]", "[::1%x/y]", "[::1]:80", "[::1]:", "[::1]:x",
         "caf\u00e9.local", "\uff0f.local", "a\u2100.local", "\ufe13.local", "\u212a.local", "xn--caf-dma.local", "\U0001f600.local", "a\U0001f600b.local",
         "\U0001f600", "[::1]\U0001f600"]
    out = [(f"host {h[:40]}", f"http://{h}/x") for h in r]
    ports = ("", ":", ":0", ":1", ":80", ":00080", ":65535", ":65536", ":99999", ":100000", ":000000", ":0000080", ":-1", ":+1", ":8a", ":8 0", ":\u0661",
             ":80:90", "::")
    out += [(f"port {p}", f"http://{ip(10, 1, 2, 3)}{p}/x") for p in ports]
    paths = ("", "/", "/a b", "/a%20b", "/a\\b", "/a#b", "/a@b", "/a?b=c", "/a?", "/a?#", "/caf\u00e9", "/a\u00a0b", "/\U0001f600", "/~!$&'()*+,;=:@", '/a"b', "/" + "a" * 495,
             "/" + "a" * 496, "/a/../b", "?x=1", "#x")
    out += [(f"path {p[:20]}", f"http://{HOME}{p}") for p in paths]
    schemes = ("http", "HTTP", "Http", "https", "HTTPS", "ftp", "rtsp", "ws", "htt", "http+x", "h.t-t+p", "1http", "+http", " http", "  http", "\thttp",
               "http ", "")
    out += [(f"scheme {s!r}", f"{s}://{HOME}/x") for s in schemes]
    out += [("no slashes", f"http:{HOME}/x"), ("one slash", f"http:/{HOME}/x"), ("three slashes", f"http:///{HOME}/x"), ("no colon", f"http//{HOME}/x"),
            ("backslashes", f"http:\\\\{HOME}\\x"), ("empty", ""), ("space", " "), ("plain word", "camera"), ("path only", "/x"),
            ("login", f"http://u:p@{HOME}/x"), ("login at end", f"http://{HOME}@/x"), ("at in query", f"http://{HOME}/x?a=b@c")]
    keys = ("password", "passwd", "pwd", "secret", "token", "apikey", "api_key", "access_token", "auth", "key", "user", "username", "login",
            "PASSWORD", "Token", "ApiKey", "tok", "tokens", "keys", "monkey", "pass", "usr", "%74oken", "to%6Ben", "TO%4BEN", "tok+en", "to%2", "%", "k%65y",
            "k\u212ay", "\u212aey", "%E2%84%AAey", "key%00", "")
    out += [(f"query key {k}", f"http://{HOME}/x?{k}=1") for k in keys]
    out += [(f"query key bare {k}", f"http://{HOME}/x?{k}") for k in ("token", "ok", "a&token", "a&&key")]
    out += [("query value key", f"http://{HOME}/x?a=token"), ("query value key2", f"http://{HOME}/x?a=b&c=key&d=user"), ("query two", f"http://{HOME}/x?a=1&user=2"),
            ("query semicolon", f"http://{HOME}/x?a=1;token=2"), ("query in host", f"http://{HOME}?token=1/x"), ("query fragment", f"http://{HOME}/x?a=1#f")]
    return out


def cases_urls() -> list:
    return [case(f"url {label}", dump(desc([with_url(url)])), 1) for label, url in url_cases()]


def cases_choice() -> list:
    out = []
    a, b, c = (variant(id=i) for i in "abc")
    out.append(case("largest area", dump(desc([variant(id="s", width=100, height=100), variant(id="l", width=300, height=300), variant(id="m", width=200, height=200)]))))
    out.append(case("area beats rate", dump(desc([variant(id="s", width=100, height=100, max_fps=240), variant(id="l", width=300, height=300, max_fps=1)]))))
    out.append(case("equal area, rate", dump(desc([variant(id="s", width=300, height=200, max_fps=10), variant(id="l", width=200, height=300, max_fps=11)]))))
    out.append(case("equal area, rate, first", dump(desc([variant(id="s", max_fps=12), variant(id="l", max_fps=12.0)]))))
    out.append(case("int and float rate", dump(desc([variant(id="s", max_fps=12), variant(id="l", max_fps=12.5)]))))
    out.append(case("last is best", dump(desc([a, variant(id="b", width=359), variant(id="c", width=360, max_fps=13)]))))
    out.append(case("too big first", dump(desc([variant(id="big", width=361), variant(id="ok", width=100)]))))
    out.append(case("too heavy first", dump(desc([variant(id="big", max_frame_bytes=48001), variant(id="ok", max_frame_bytes=100)]))))
    out.append(case("public beats nothing", dump(desc([with_url(f"http://{ip(8, 8, 8, 8)}/x", id="p", width=360, height=360), variant(id="home", width=100, height=100)]))))
    out.append(case("https first", dump(desc([with_url(f"https://{HOME}/x", id="s"), variant(id="home", width=100, height=100)]))))
    out.append(case("rtsp first", dump(desc([variant(id="r", transport={"kind": "rtsp", "url": "rtsp://cam.local/x"}), variant(id="home", width=100, height=100)]))))
    out.append(case("h264 first", dump(desc([variant(id="h", codec="h264"), variant(id="home", width=100, height=100)]))))
    out.append(case("name first", dump(desc([with_url("http://cam.example/x", id="n"), variant(id="home", width=100, height=100)]))))
    for e in range(4):
        out.append(case(f"bus vs http env {e}", dump(desc([bus_variant(id="b", width=300, height=300), variant(id="h", width=200, height=200)])), e))
        out.append(case(f"http vs bus env {e}", dump(desc([variant(id="h", width=300, height=300), bus_variant(id="b", width=200, height=200)])), e))
        out.append(case(f"bus tie env {e}", dump(desc([bus_variant(id="b"), variant(id="h")])), e))
    out.append(case("bus broker", dump(desc([variant(transport={"kind": "bus", "lane": "cam", "broker": "mq.local:1883"})])), 2))
    out.append(case("cap exact", dump(desc([variant(max_frame_bytes=48000)]))))
    out.append(case("cap over", dump(desc([variant(max_frame_bytes=48001)]))))
    out.append(case("cap ceiling", dump(desc([variant(max_frame_bytes=16777216)])), 1))
    out.append(case("duplicate id", dump(desc([a, a]))))
    out.append(case("duplicate id later", dump(desc([a, variant(id="b"), variant(id="a", width=10)]))))
    out.append(case("duplicate id by escape", '{"schema":"composeio.media/1","live":true,"variants":[' + dump(variant(id="a")) + "," +
                    dump(variant(id=Raw('"\\u0061"'))) + '],"updated_at":1}'))
    out.append(case("one good one broken", dump(desc([a, variant(id="b", width=0)]))))
    out.append(case("one good one unknown key", dump(desc([a, variant(id="b", extra=1)]))))
    out.append(case("one good one missing key", dump(desc([a, variant(id="b", max_fps=DROP)]))))
    out.append(case("one good one not an object", dump(desc([a, 5]))))
    out.append(case("one good one empty", dump(desc([a, {}]))))
    return out


def cases_variant_counts() -> list:
    out = []
    tiny = {"codec": "jpeg", "width": 1, "height": 1, "max_fps": 1, "max_frame_bytes": 1, "transport": {"kind": "bus", "lane": "a"}}
    for n in (1, 2, 7, 8, 9, 10):
        vs = [dict(tiny, id=f"v{i}") for i in range(n)]
        out.append(case(f"{n} tiny variants", dump(desc(vs, updated_at=0)), 2))
    vs = [dict(tiny, id=f"v{i}") for i in range(8)]
    vs[7]["id"] = "v0"
    out.append(case("8 tiny, repeated id", dump(desc(vs, updated_at=0)), 2))
    for n in (3, 4, 5, 6):
        out.append(case(f"{n} variants", dump(desc([variant(id=f"v{i}", transport={"kind": "bus", "lane": "l"}) for i in range(n)])), 2))
    return out


def cases_keys_and_order() -> list:
    out = []
    rng = random.Random(SEED)
    top = list(desc().items())
    for i, perm in enumerate(itertools.permutations(top)):
        if i % 3 == 0:
            out.append(case(f"top order {i}", dump(dict(perm))))
    vitems = list(variant().items())
    for i in range(12):
        rng.shuffle(vitems)
        out.append(case(f"variant order {i}", dump(desc([dict(vitems)]))))
    titems = [("kind", "bus"), ("lane", "cam")]
    out.append(case("transport order", dump(desc([variant(transport=dict(reversed(titems)))])), 2))
    out.append(case("http transport order", dump(desc([variant(transport={"url": f"http://{HOME}/x", "kind": "http-mjpeg"})]))))
    return out


def cases_escapes() -> list:
    out = []
    t = dump(desc())
    for old, new, label in (('"schema"', '"sch\\u0065ma"', "escaped schema key"), ('"live"', '"l\\u0069ve"', "escaped live key"),
                            ('"id"', '"\\u0069d"', "escaped id key"), ('"id":"a"', '"id":"\\u0061"', "escaped id value"),
                            ('"jpeg"', '"jp\\u0065g"', "escaped codec"), ('composeio.media/1', 'composeio\\u002emedia\\/1', "escaped schema value"),
                            ('"kind"', '"k\\u0069nd"', "escaped kind key"), ('http-mjpeg', 'http\\u002dmjpeg', "escaped kind value"),
                            ('"url"', '"ur\\u006c"', "escaped url key"), (f"http://{HOME}", f"http:\\/\\/{HOME}", "escaped slashes in url"),
                            ('"live":true', '"live":tru\\u0065', "escape in a literal"), ('"width":360', '"wid\\u0074h":360', "escaped width key"),
                            ('f.mjpg', 'f\\u002Emjpg', "upper case hex digit"), ('f.mjpg', 'f\\u002emjpg', "lower case hex digit"),
                            ('f.mjpg', 'f\\u00', "short escape"), ('f.mjpg', 'f\\u00zz', "bad hex"), ('f.mjpg', 'f\\x41', "bad escape x"),
                            ('f.mjpg', 'f\\a', "bad escape a"), ('f.mjpg', 'f\\u0000', "NUL escape"), ('f.mjpg', 'f\\ud83d\\ude00', "surrogate pair"),
                            ('f.mjpg', 'f\\ud83d', "lone high surrogate"), ('f.mjpg', 'f\\ude00', "lone low surrogate"), ('f.mjpg', 'f\\ud83dx', "high surrogate and a letter"),
                            ('f.mjpg', 'f\\u00e9', "e acute"), ('f.mjpg', 'f\\u0085', "C1 control"), ('f.mjpg', 'f\\u007f', "DEL"), ('f.mjpg', 'f\\u0020', "space escape"),
                            ('f.mjpg', 'f\\n', "newline escape"), ('f.mjpg', 'f\\t', "tab escape"), ('f.mjpg', 'f\\b', "backspace escape"), ('f.mjpg', 'f\\"', "quote escape"),
                            ('f.mjpg', 'f\\\\', "backslash escape"), ('f.mjpg', 'f\\', "backslash at the end of the string")):
        out.append(case(label, t.replace(old, new, 1), 1))
    for label, raw in (("raw tab in url", b'\t'), ("raw newline in url", b'\n'), ("raw 0x01", b'\x01'), ("raw DEL", b'\x7f'), ("raw C1", "\u0085".encode()),
                       ("raw e acute", "\u00e9".encode()), ("raw emoji", "\U0001f600".encode()), ("invalid byte", b'\xff'), ("overlong", b'\xc0\xaf'),
                       ("surrogate bytes", b'\xed\xa0\x80'), ("truncated sequence", b'\xe2\x82'), ("above 10FFFF", b'\xf4\x90\x80\x80'), ("raw NUL", b'\x00')):
        out.append(case(label, t.encode().replace(b"f.mjpg", b"f" + raw + b"x", 1), 1))
    out.append(case("BOM", b"\xef\xbb\xbf" + t.encode(), 1))
    out.append(case("BOM and null", b"\xef\xbb\xbfnull"))
    out.append(case("utf-16", t.encode("utf-16"), 1))
    out.append(case("non-ASCII unknown key", dump(desc(**{"caf\u00e9": 1})), 1))
    out.append(case("non-ASCII, foreign schema", '{"schema":"x","caf\u00e9":"\u20ac\U0001f600"}'))
    return out


def cases_json_syntax() -> list:
    out = []
    t = dump(desc())
    for label, text in (("trailing comma object", t[:-1] + ",}"), ("trailing comma array", t.replace("}],", "},],", 1)), ("single quotes", t.replace('"', "'")),
                        ("unquoted key", t.replace('"live"', "live", 1)), ("comment", t + " // x"), ("comment block", "/* x */" + t), ("two values", t + t),
                        ("trailing garbage", t + " x"), ("trailing NUL char text", t + "\u0000"), ("leading comma", "{," + t[1:]), ("missing colon", t.replace('"live":', '"live"', 1)),
                        ("missing comma", t.replace(',"live"', ' "live"', 1)), ("extra colon", t.replace('"live":', '"live"::', 1)), ("empty key", dump(desc(**{"": 1}))),
                        ("white space ok", " \t\r\n" + t.replace(",", " , ").replace(":", " : ") + " \n"), ("form feed", "\x0c" + t), ("vertical tab", "\x0b" + t),
                        ("nbsp", "\u00a0" + t), ("line separator", "\u2028" + t), ("array top", "[" + t + "]"), ("number top", "5"), ("string top", '"x"'), ("true top", "true"),
                        ("null in object", "{\"schema\":null}"), ("tru", "tru"), ("nul", "nul"), ("NULL", "NULL"), ("Null", "Null"), ("null comma", "null,"),
                        ("empty object spaces", "{ }"), ("empty object newline", "{\n}"), ("empty object tab", "{\t}"), ("empty object x", "{}x"), ("empty object comma", "{,}"),
                        ("empty array", "[]"), ("empty spaces", " \t\r\n "), ("empty", ""), ("one space", " "), ("only form feed", "\x0c"), ("braces", "{{}}"), ("open", "{"),
                        ("quote", '"'), ("colon", ":"), ("nan", "NaN"), ("null object", '{"schema":"composeio.media/1","live":null}')):
        out.append(case(label, text, 1))
    out.append(case("null bytes only", b"\x00"))
    out.append(case("null then text", b"\x00" + t.encode(), 1))
    cut = dump(desc())
    for k in range(0, len(cut), 7):
        out.append(case(f"cut at {k}", cut[:k], 1))
    return out


def cases_gone() -> list:
    """Empty, null and {} with white space round them and inside the braces.  Both sides take the four JSON
    characters (space, tab, carriage return, line feed) and no others: a vertical tab, a form feed, the other
    ASCII separators, a no-break space, the Unicode spaces, a line separator and a byte order mark are not white
    space here, so such a text is not gone."""
    json_ws = (" ", "\t", "\r", "\n", " \t\r\n \n")
    other_ws = ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\xa0", "\u1680", "\u2003", "\u2028", "\u2029",
                "\u202f", "\u3000", "\ufeff", "\x00")
    out = []
    for name, ws_list in (("json white space", json_ws), ("other white space", other_ws)):
        for w in ws_list:
            shown = w.encode("unicode_escape").decode("ascii")
            out.append(case(f"{name} {shown} only", w, 1))
            for word in ("null", "{}"):
                out.append(case(f"{name} {shown} before {word}", w + word, 1))
                out.append(case(f"{name} {shown} after {word}", word + w, 1))
                out.append(case(f"{name} {shown} round {word}", w + word + w, 1))
            out.append(case(f"{name} {shown} inside braces", "{" + w + "}", 1))
            out.append(case(f"{name} {shown} inside braces, round", w + "{" + w + "}" + w, 1))
    for text in ("nullnull", "null null", "{} {}", "{}null", "null{}", "{ null }", "{\"\": 1}", "[]", "[ ]", "{}\n\n", "\n\n{ \n }\n\n"):
        out.append(case(f"gone-like text {text!r}", text, 1))
    return out


def cases_skipping() -> list:
    """Texts that the reader steps over without using: repeated keys after nested members, brackets and braces inside strings,
    arrays and objects mixed, and nesting from a few levels to as deep as 1024 bytes allow (the board has no limit of its own)."""
    out = []
    pre = '{"schema":"x",'
    for label, body in (
            ("repeat after a nested array", '"a":[1,[2,[3]]],"b":0,"a":2}'),
            ("repeat after an object in an array", '"a":[{"k":[]},{}],"a":1}'),
            ("repeat after brackets in a string", '"a":"]}[{","b":1,"a":2}'),
            ("repeat after escaped quotes and brackets", '"a":"\\"]}\\"","b":{"c":[{}]},"b":1}'),
            ("repeat of an escaped key", '"a":{"x":[1]},"\\u0061":1}'),
            ("repeat of a key with a bracket in it", '"a]":[],"b":{"a]":1},"a]":3}'),
            ("repeat after a number and a literal", '"a":-1.5e3,"b":true,"c":null,"d":false,"a":1}'),
            ("repeat after nested empties", '"a":[],"b":{},"c":[[]],"d":[{}],"a":1}'),
            ("same keys at different depths", '"a":{"a":{"a":[{"a":1}]}},"b":{"a":1}}'),
            ("repeat after brackets in a string inside an array", '"b":["]}"],"a":1,"a":2}'),
            ("repeat after brackets in a string inside an object", '"b":{"k":"}]"},"a":1,"a":2}'),
            ("repeat after a quote and brackets inside an array", '"b":["\\"}]\\""],"a":1,"a":2}'),
            ("repeat after an opening bracket in a string inside an array", '"b":["[[{"],"a":1,"a":2}'),
            ("a schema key one level down", '"a":{"schema":"composeio.media/1"}}'),
            ("a schema key in an array", '"a":[{"schema":"composeio.media/1"}]}'),
            ("same key in sibling arrays", '"a":[{"k":1}],"b":[{"k":2}],"c":{"k":3}}'),
            ("member after a deep sibling", '"a":' + "[" * 10 + "]" * 10 + ',"b":' + "[" * 10 + "]" * 10 + "}"),
            ("repeat after a deep sibling", '"a":' + "[" * 10 + "]" * 10 + ',"b":1,"a":2}'),
            ("whitespace in the members", '\n "a" : [ 1 , { "b" : [ ] } ] ,\t"c" : { } , "a" : 1 }'),
            ("trailing comma in a nested object", '"a":{"b":1,}}'),
            ("trailing comma in a nested array", '"a":[1,]}'),
            ("missing colon in a nested object", '"a":{"b" 1}}'),
            ("missing comma in a nested array", '"a":[1 2]}'),
            ("mismatched brackets", '"a":[1}}'),
            ("mismatched braces", '"a":{"b":1]}'),
            ("a nested value that is cut", '"a":[1,{"b":'),
            ("a lone colon after a key", '"a":}')):
        out.append(case(f"foreign schema, {label}", pre + body, 1))
        out.append(case(f"good schema, {label}", pre.replace('"x"', '"composeio.media/1"') + body, 1))
    # the url and the broker share one room while a transport is read: a transport that holds both is refused, whichever comes
    # last and whatever the broker's text is (here it is itself a good url)
    good = f"http://{HOME}:8090/a"
    for label, members in (("url then broker", f'"url":"{good}","broker":"{good}"'), ("broker then url", f'"broker":"{good}","url":"{good}"'),
                           ("url then broker that is a host", f'"url":"{good}","broker":"cam.local:1883"'),
                           ("broker that is a url, then a bad url", f'"broker":"{good}","url":"x"')):
        for kind in ("http-mjpeg", "rtsp"):
            tr = '{"kind":"' + kind + '",' + members + "}"
            out.append(case(f"{kind} with {label}", dump(desc(variants=[variant(transport=Raw(tr))])), 1))
    for opener, closer, name, depths in (("[", "]", "array", (15, 16, 17, 100, 300, 490)), ('{"k":', "}", "object", (15, 16, 17, 60, 150)),
                                          ('[{"k":', "}]", "mixed", (15, 16, 17, 40, 100))):
        for depth in depths:
            inner = ("1" if closer != "]" else "")
            out.append(case(f"foreign schema, {name} nesting {depth} below the top",
                            pre + '"a":' + opener * depth + inner + closer * depth + "}", 1))
            out.append(case(f"good schema, {name} nesting {depth} below the top",
                            pre.replace('"x"', '"composeio.media/1"') + '"a":' + opener * depth + inner + closer * depth + "}", 1))
    for depth in (1, 16, 17, 30, 120):                     # a repeated key deep down, and one that is only like it
        deep = '{"k":' * depth
        out.append(case(f"foreign schema, repeated key at nesting {depth}", pre + '"a":' + deep + '{"d":1,"d":2}' + "}" * depth + "}", 1))
        out.append(case(f"foreign schema, the same key at nesting {depth} and above it", pre + '"d":1,"a":' + deep + '{"d":1}' + "}" * depth + "}", 1))
        out.append(case(f"foreign schema, repeated key after a deep sibling at {depth}", pre + '"a":' + deep + "1" + "}" * depth + ',"b":1,"b":2}', 1))
    return out


def cases_schema() -> list:
    out = []
    for value in ('"composeio.media/1"', '"composeio.media/2"', '"composeio.media/10"', '"composeio.media/0"', '"composeio.media/1 "', '" composeio.media/1"',
                  '"Composeio.media/1"', '"composeio.media/1\\u0000"', '"composeio.media"', '"composeio.media/1.0"', '""', "null", "1", "true", "[]", '["composeio.media/1"]',
                  '{"a":1}', '"\\ud800"', '"composeio\\u002Emedia/1"'):
        out.append(case(f"schema {value}", dump(desc(schema=Raw(value))), 1))
        out.append(case(f"schema {value}, nothing else", '{"schema":' + value + "}", 1))
        out.append(case(f"schema {value}, last", '{"live":5,"variants":3,"updated_at":"x","schema":' + value + "}", 1))
    t = {"schema": "composeio.media/2", "live": True, "variants": [variant(width=0, extra=1)], "updated_at": -5}
    out.append(case("foreign schema, broken variants", dump(t)))
    out.append(case("foreign schema, missing keys", '{"schema":"x","live":true}'))
    out.append(case("foreign schema, unknown keys", '{"schema":"x","password":"p","token":1}'))
    out.append(case("foreign schema, repeated schema", '{"schema":"x","schema":"composeio.media/1"}'))
    out.append(case("foreign schema, repeated other key", '{"schema":"x","live":1,"live":2}'))
    out.append(case("foreign schema, nested repeat", '{"schema":"x","a":{"b":1,"b":2}}'))
    out.append(case("foreign schema, nested repeat by escape", '{"schema":"x","a":{"b":1,"\\u0062":2}}'))
    out.append(case("foreign schema, same key in two objects", '{"schema":"x","a":{"b":1},"c":{"b":2}}'))
    out.append(case("foreign schema, NaN", '{"schema":"x","a":NaN,"b":-Infinity}'))
    out.append(case("foreign schema, bad number", '{"schema":"x","a":01}'))
    out.append(case("foreign schema, bad string", '{"schema":"x","a":"\\q"}'))
    out.append(case("foreign schema, raw control", b'{"schema":"x","a":"\x01"}'))
    out.append(case("foreign schema, raw NUL escape", '{"schema":"x","a":"\\u0000"}'))
    out.append(case("foreign schema, lone surrogate", '{"schema":"x","a":"\\ud800"}'))
    out.append(case("foreign schema, invalid utf-8", b'{"schema":"x","a":"\xff"}'))
    out.append(case("foreign schema, trailing comma", '{"schema":"x",}'))
    out.append(case("foreign schema, cut", '{"schema":"x"'))
    out.append(case("foreign schema, array top", '[{"schema":"x"}]'))
    for depth in (1, 4, 14, 15, 16, 17, 18, 40, 200, 500):
        out.append(case(f"foreign schema, depth {depth}", '{"schema":"x","a":' + "[" * depth + "]" * depth + "}"))
        out.append(case(f"foreign schema, object depth {depth}", '{"schema":"x","a":' + '{"k":' * depth + "1" + "}" * depth + "}"))
        out.append(case(f"good schema, depth {depth}", '{"schema":"composeio.media/1","a":' + "[" * depth + "]" * depth + "}"))
    out.append(case("foreign schema, depth 1100", '{"schema":"x","a":' + "[" * 500 + "]" * 500 + "}"))
    out.append(case("variants as array of arrays", dump(desc([[variant()]]))))
    return out


def cases_sizes() -> list:
    """Texts round the limit of 1024 bytes."""
    out = []
    base = dump(desc([variant(id="a", width=360, height=360)]))
    for n in (1020, 1022, 1023, 1024, 1025, 1026, 1030, 2000, 4097):
        pad = n - len(base)
        out.append(case(f"padded to {n} inside", base.replace("{", "{" + " " * pad, 1), 1))
        out.append(case(f"padded to {n} after", base + " " * pad, 1))
        out.append(case(f"padded to {n} before", " " * pad + base, 1))
    for n in (1023, 1024, 1025):
        text = base.replace("f.mjpg", "f" + "a" * (n - len(base) - 1) + ".m", 1)
        out.append(case(f"url grown to {n}", text, 1))
    for n in (1022, 1023, 1024, 1025, 1026):
        extra = '{"schema":"x","k":"' + "\u00e9" * ((n - 20) // 2) + '"}'
        out.append(case(f"foreign schema, {len(extra.encode())} bytes {len(extra)} characters", extra, 1))
        out.append(case(f"foreign schema, grown to {n}", ('{"schema":"x","k":"' + "a" * (n - 20) + '"}'), 1))
    out.append(case("big whitespace", " " * 1025, 1))
    out.append(case("big null", "null" + " " * 1030, 1))
    out.append(case("1024 of x", "x" * 1024, 1))
    out.append(case("1025 of x", "x" * 1025, 1))
    return out


def cases_long_keys() -> list:
    """A key repeated at 95, 96, 97 and 120 characters, spelled alike or with one escape (first or second spelling), and a key that is NOT
    repeated at the same lengths, all under a foreign schema.  The board compares keys decoded, in a buffer of 96 bytes: a key of 96 or
    more decoded bytes that is spelled differently the second time is not seen as repeated (reason 2)."""
    out = []
    for n in (95, 96, 97, 120):
        plain = "a" * n
        esc = "\\u0061" + "a" * (n - 1)               # the same key, its first character written as an escape
        tail = "\\u0062"                                # a last character that makes it another key
        for label, k1, k2, repeated in (("plain twice", plain, plain, True), ("escape second", plain, esc, True), ("escape first", esc, plain, True),
                                        ("escape twice", esc, esc, True), ("other key", plain, plain[:-1] + "b", False),
                                        ("other key by escape", plain, plain[:-1] + tail, False)):
            out.append(case(f"foreign schema, key of {n}, {label}", '{"schema":"x","%s":1,"%s":2}' % (k1, k2)))
        three = "\\u0061\\u0061" + plain[2:]
        out.append(case(f"foreign schema, key of {n}, three spellings", '{"schema":"x","%s":1,"%s":2,"%s":3}' % (plain, esc, three)))
        out.append(case(f"foreign schema, key of {n}, the third spelled as the first", '{"schema":"x","%s":1,"%s":2,"%s":3}' % (plain, esc, plain)))
    return out


def cases_nul_keys() -> list:
    """A key that holds an escaped NUL is compared by length and bytes like any other: spelled alike, spelled two ways, a prefix with another
    tail after the NUL, at the top and nested, under a foreign schema and under the board's own, and in long keys."""
    out = []
    pairs = [("alike", 'a\\u0000', 'a\\u0000'), ("two ways", 'a\\u0000', '\\u0061\\u0000'), ("two ways, newline", '\\n\\u0000', '\\u000a\\u0000'),
             ("two ways, hex case", '\\u000a\\u0000', '\\u000A\\u0000'), ("two ways, slash", '\\/\\u0000', '/\\u0000'), ("NUL only", '\\u0000', '\\u0000'),
             ("tail after the NUL, other", 'a\\u0000b', 'a\\u0000c'), ("tail after the NUL, same", 'a\\u0000b', 'a\\u0000b'),
             ("tail after the NUL, escaped", 'a\\u0000b', 'a\\u0000\\u0062'), ("prefix before a NUL", 'a', 'a\\u0000'), ("NUL then a tail", 'a\\u0000', 'a\\u0000b'),
             ("tail first", 'a\\u0000b', 'a'), ("two NULs and one", 'a\\u0000\\u0000', 'a\\u0000'), ("NUL in front", '\\u0000a', 'a')]
    for label, k1, k2 in pairs:
        out.append(case(f"foreign schema, NUL key, {label}", '{"schema":"x","%s":1,"%s":2}' % (k1, k2)))
        out.append(case(f"foreign schema, nested NUL key, {label}", '{"schema":"x","o":{"%s":1,"%s":2}}' % (k1, k2)))
        out.append(case(f"foreign schema, NUL key in an array of objects, {label}", '{"schema":"x","o":[{"%s":1,"%s":2}]}' % (k1, k2)))
        out.append(case(f"own schema, NUL key, {label}", dump(desc())[:-1] + ',"%s":1,"%s":2}' % (k1, k2)))
    for n in (94, 95, 96, 97):                      # a long key with a NUL inside: held whole up to 95 bytes decoded
        mid, tail = "a" * (n // 2) + "\\u0000", "a" * (n - n // 2 - 1)
        alike, other = mid + tail, mid + tail[:-1] + "b"
        spelled = "\\u0061" + mid[1:] + tail
        for label, k1, k2 in (("alike", alike, alike), ("two ways", alike, spelled), ("other tail", alike, other), ("other tail by escape", alike, mid + tail[:-1] + "\\u0062")):
            out.append(case(f"foreign schema, long NUL key of {n}, {label}", '{"schema":"x","%s":1,"%s":2}' % (k1, k2)))
            out.append(case(f"foreign schema, nested long NUL key of {n}, {label}", '{"schema":"x","o":{"%s":1,"%s":2}}' % (k1, k2)))
    return out


def all_cases() -> list:
    parts = (cases_good, cases_top_keys, cases_numbers, cases_strings, cases_transport, cases_urls, cases_choice, cases_variant_counts,
             cases_keys_and_order, cases_escapes, cases_json_syntax, cases_gone, cases_skipping, cases_schema, cases_long_keys, cases_nul_keys, cases_sizes)
    return [c for part in parts for c in part()]


# ---------------------------------------------------------------- the address tables

def addr_texts() -> list:
    out = []
    for a, b in ((127, 0), (126, 0), (128, 0), (10, 0), (9, 0), (11, 0), (172, 15), (172, 16), (172, 31), (172, 32), (192, 167), (192, 168),
                 (192, 169), (169, 253), (169, 254), (169, 255), (8, 8), (0, 0), (255, 255), (224, 0), (100, 64), (192, 0)):
        out += [ip(a, b, 0, 1), ip(a, b, 255, 255), ip(a, b, 0, 0), ip(a, b, 1, 2)]
    out += ["", " ", "1", "1.2", "1.2.3", "1.2.3.4.5", "a.b.c.d", q("10~1~2~3 "), q(" 10~1~2~3"), q("10~1~2~3\n"), "010.1.2.3", q("10~00~2~3"), q("10~1~2~03"),
            q("10~1~2~256"), q("10~1~2~1000"), q("10~1~2~-1"), q("10~1~2~+1"), q("10~1~2~3."), q(".10~1~2~3"), "10..2.3", q("10~1~2~0003"), "0x0a.1.2.3", "167838211",
            q("10~1~2~\u0663"), "::1", q("::ffff:10~1~2~3"), "cam.local", q("10~1~2~3/8"), q("10~1~2~3:80"), "١٠.1.2.3"]
    return out


def mdns_texts() -> list:
    return ["a.local", "cam-1.local", "a.b.local", "local", ".local", "a.", "a.LOCAL", "a.Local", "-a.local", "a-.local", "a_b.local", "a..local", "1.2.3.4.local",
            "a" * 63 + ".local", "a" * 64 + ".local", "A.local", "a b.local", "a.local.", "a.localx", "xa.local", "", "é.local", "a.local\n", "local.local",
            "a-b-c.local", "a--b.local", "0.local"]


_QUAD = re.compile(rb"[0-9]+(?:\.[0-9]+){3,}")


def _lit(b: bytes) -> str:
    """A C string of the bytes.  The dots of a dotted number go through a macro, so that no whole address stands in the header."""
    dots = {i for m in _QUAD.finditer(b) for i in range(m.start(), m.end()) if b[i] == 0x2E}
    out = '"'
    for i, c in enumerate(b):
        ch = chr(c)
        if i in dots:
            out += '" MVD_DOT "'
        elif ch == '"':
            out += '\\"'
        elif ch == "\\":
            out += "\\\\"
        elif 32 <= c < 127 and ch != "?":
            out += ch
        else:
            out += "\\%03o" % c
    return out + '"'


def _chosen_fields(word: str, ans: Answer) -> tuple:
    """id, kind, lane, host, port, path, width, height, max_frame_bytes, rate of the chosen variant (empty for none)."""
    v, parsed = ans.chosen, ans.parsed
    if word not in ("ok", "stopped") or v is None:
        return ('""', 0, '""', '""', 0, '""', 0, 0, 0, "0.0")
    kind = 1 if v.transport.kind == "http-mjpeg" else 2
    host, port, path = parsed if parsed else ("", 0, "")
    return (_lit(v.id.encode()), kind, _lit((v.transport.lane or "").encode()), _lit(host.encode()), port, _lit(path.encode()),
            v.width, v.height, v.max_frame_bytes, repr(float(v.max_fps)))


def _emit_cases(w, cases) -> None:
    w("static const MvCorpusCase kMvCorpusCases[] = {")
    for label, raw, env in cases:
        ans = python_answer(raw, ENVS[env])
        word, exc = expectation(raw, ans)
        shown = re.sub(r"[0-9]+(?:\.[0-9]+){3,}", lambda m: m.group(0).replace(".", "~"), label)         # no whole address in a comment either
        w("    /* %s */" % shown.replace("*/", "* /").encode("ascii", "backslashreplace").decode())
        head = (_lit(raw), len(raw), env, word, ans.word, exc)
        w('    {%s, %d, %d, "%s", "%s", %d, %s, %d, %s, %s, %d, %s, %d, %d, %d, %s},' % (head + _chosen_fields(word, ans)))
    w("};")
    w("static const int kMvCorpusCaseCount = %d;" % len(cases))


def _emit_header(w) -> None:
    w("/*")
    w(" * mv_desc_corpus_generated.h -- AUTO-GENERATED. DO NOT HAND-EDIT.")
    w(" *")
    w(" * Generated by python/scripts/gen_mv_desc_corpus_header.py; the oracle is composeio.media (the parser and the")
    w(" * chooser) and the media_view widget's address rules.  Driven by cyd/src/mv_core_corpus_selftest.cpp.")
    w(" */")
    w("#ifndef MV_DESC_CORPUS_GENERATED_H")
    w("#define MV_DESC_CORPUS_GENERATED_H")
    w("")
    w("#include <cstddef>")
    w("")
    w("#define MVD_DOT \".\"   /* the dots of a dotted number are written through this, so no whole address stands here */")
    w("")
    w("struct MvCorpusEnv { int max_width, max_height; unsigned max_frame_bytes; int http, bus; };")
    w("struct MvCorpusCase {")
    w("    const char* text;          /* the description (may hold bytes that are not text) */")
    w("    size_t len;")
    w("    int env;                   /* index into kMvCorpusEnvs */")
    w("    const char* word;          /* what the firmware must say: ok, stopped, unsupported, gone, bad */")
    w("    const char* python_word;   /* what Python says; differs from `word` only when `exception` is not 0 */")
    w("    int exception;             /* 0, or the number of the reason in kMvCorpusExceptions */")
    w("    const char* id;            /* the chosen variant (ok, stopped) */")
    w("    int kind;                  /* 1 http-mjpeg, 2 bus */")
    w("    const char* lane;")
    w("    const char* host;")
    w("    int port;")
    w("    const char* path;")
    w("    int width, height;")
    w("    unsigned max_frame_bytes;")
    w("    double rate;")
    w("};")
    w("struct MvCorpusAddr { const char* text; int allowed; };")
    w("struct MvCorpusName { const char* text; int mdns; };")
    w("")


def _emit_tail(w, cases) -> None:
    w("static const MvCorpusEnv kMvCorpusEnvs[] = {")
    for e in ENVS:
        w("    {%d, %d, %d, %d, %d}," % (e[0], e[1], e[2], int(e[3]), int(e[4])))
    w("};")
    w("static const char* const kMvCorpusExceptions[] = {")
    for e in EXCEPTIONS:
        w("    %s," % _lit(e.encode()))
    w("};")
    w("static const MvCorpusAddr kMvCorpusAddrs[] = {")
    for t in addr_texts():
        w("    {%s, %d}," % (_lit(t.encode("utf-8")), int(mv.address_allowed(t))))
    w("};")
    w("static const int kMvCorpusAddrCount = %d;" % len(addr_texts()))
    w("static const MvCorpusName kMvCorpusNames[] = {")
    for t in mdns_texts():
        w("    {%s, %d}," % (_lit(t.encode("utf-8")), int(mv._LOCAL.fullmatch(t) is not None)))
    w("};")
    w("static const int kMvCorpusNameCount = %d;" % len(mdns_texts()))
    w("")
    w("#endif /* MV_DESC_CORPUS_GENERATED_H */")
    w("")


def main() -> int:
    cases = all_cases()
    lines: list = []
    _emit_header(lines.append)
    _emit_cases(lines.append, cases)
    _emit_tail(lines.append, cases)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("wrote %s (%d descriptions)" % (OUT, len(cases)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
