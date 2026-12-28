#!/usr/bin/env python3
"""
gen_bus_build_corpus_header.py -- the corpus of what a board publishes with BusTransport::publish -> C++ header.

A board that publishes a state with an object in `val`, an event with `evt` and `data`, or a retained state with an
age limit (`exp`) builds the JSON message itself (cyd/src/bus_mqtt_build.h, bus_mqtt_json.h).  Python is the other end:
its json module reads the message and composebus.BusMessage.from_json turns it back into a message.  So the oracle
here is Python's own writer and reader:

  * the message of each publish case is written here with json.dumps(ensure_ascii=False, separators=(",", ":")), in the
    board's key order; the board must write the same bytes;
  * each message read back with json.loads and BusMessage.from_json must give the namespace, type, value, event tag, data,
    source, scope and sequence that went in, and `exp` under composeio.transport_mqtt.EXPIRY_KEY;
  * the QoS and the retain rule of the two types come from composeio.transport_mqtt (_QOS_MAP, RETAIN_BY_TYPE);
  * a JSON text that Python's json.loads refuses is one the board must refuse; one it takes, the board takes too, except
    the texts of a rule of the board's own, each named by its rule in the table `kBusJsonRules`.

REGENERATE after any change to the cases:
    python3 python/scripts/gen_bus_build_corpus_header.py
(python/tests/test_wire_codes_firmware_parity.py fails if you forget.)  Driven by cyd/src/bus_mqtt_build_selftest.cpp
(env:native_bus_build).
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "python"))
sys.path.insert(0, os.path.join(REPO, "python", "composebus"))
OUT = os.path.join(REPO, "cyd", "test", "bus_build_corpus_generated.h")

from composebus.transport import MessageType  # noqa: E402
from composeio.transport_mqtt import _QOS_MAP, EXPIRY_KEY, RETAIN_BY_TYPE  # noqa: E402

SRC = "iwbox"


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


# (ns, type, value, evt, data, retain, expiry_s, seq): value and data are Python values; None = left out
STATES = [
    ("print_services/imagewriter/status", "state", {"state": "ready"}, "", None, True, 90, 4),
    ("print_services/imagewriter/status", "state", {"state": "offline"}, "", None, True, 0, 0),
    ("a/b", "state", "text", "", None, False, 0, 1),
    ("a/b", "state", "", "", None, False, 0, 1),
    ("a/b", "state", 0, "", None, False, 0, 1),
    ("a/b", "state", -17, "", None, False, 0, 1),
    ("a/b", "state", 87.5, "", None, False, 0, 2),
    ("a/b", "state", 1e-7, "", None, False, 0, 2),
    ("a/b", "state", 12345678901, "", None, False, 0, 2),
    ("a/b", "state", True, "", None, True, 30, 3),
    ("a/b", "state", False, "", None, False, 0, 3),
    ("a/b", "state", None, "", None, False, 0, 3),
    ("a/b", "state", [], "", None, False, 0, 1),
    ("a/b", "state", {}, "", None, False, 0, 1),
    ("a/b", "state", [1, 2.5, "x", None, True, {"k": [1, {"z": []}]}], "", None, True, 600, 9),
    ("a/b", "state", {"quote": 'say "hi"', "back": "a\\b", "nl": "l1\nl2", "tab": "\t", "ctl": "\x01\x1f"}, "", None, False, 0, 5),
    ("a/b", "state", {"uni": "caf\u00e9 \u20ac \U0001f600", "esc": "\u2028"}, "", None, False, 0, 5),
    ("a/b", "state", {"deep": {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}}, "", None, False, 0, 6),
    ("a/b", "state", {"k": "v" * 200}, "", None, True, 3600, 4294967295),
    ("caf\u00e9/\u20ac", "state", {"state": "ok"}, "", None, True, 90, 12),
    ('odd"name\\x', "state", {"state": "ok"}, "", None, False, 0, 12),
    ("n" * 95, "state", {"state": "ok"}, "", None, False, 0, 12),
    ("a/b", "state", None, "", None, True, 60, 7),
    ("a/b", "state", 4294967296, "", None, True, 4294967295, 7),
]
EVENTS = [
    ("print_services/imagewriter/result", "event", None, "result", {"job_id": "j1", "status": "done"}, False, 0, 5),
    ("a/b", "event", None, "tick", None, False, 0, 1),
    ("a/b", "event", None, "tick", {}, False, 0, 1),
    ("a/b", "event", None, "x", {"n": 1, "list": [1, 2, 3], "o": {"p": None}}, False, 0, 2),
    ("a/b", "event", None, 'q"uote', {"a": 1}, False, 0, 3),
    ("a/b", "event", None, "back\\slash", {"a": 1}, False, 0, 3),
    ("a/b", "event", None, "caf\u00e9", {"a": "\u20ac"}, False, 0, 3),
    ("a/b", "event", None, "t" * 23, {"a": 1}, False, 0, 3),
    ("a/b", "event", None, "line\nbreak", {"a": 1}, False, 0, 3),
    ("a/b", "event", None, "u", {"text": "\x01\x02\U0001f600"}, False, 0, 4294967295),
]
# value texts the caller hands over that are not Python's own compact form: the text goes into the message as it is
VERBATIM_VALUES = [
    ' {"a" : 1 } ', "[ 1 , 2 ]", "\n[1,\n2]\n", '"a\\/b"', '"\\u00e9\\ud83d\\ude00"', "1.0", "1E5", "-0", "0.5e-3", "  true",
    "null  ", '{"a":1,"a":2}', '"\\u0000"', "1e999",
]


def message(case: tuple) -> str:
    """The message of a case, (ns, type, val text, evt, data text, retain, exp, seq, ...), in the board's key order (Python's:
    BusMessage.to_json writes ns, type, src, scope, seq and then val, evt, data; exp is added last by the transport), each
    text written by json.dumps; val and data are the texts given."""
    ns, type_, val_json, evt, data_json, retain, exp_s, seq = case[:8]
    out = '{"ns":%s,"type":%s,"src":%s,"scope":"global","seq":%d' % (dumps(ns), dumps(type_), dumps(SRC), seq)
    if val_json is not None:
        out += ',"val":' + val_json
    if type_ == "event":
        out += ',"evt":' + dumps(evt)
        if data_json is not None:
            out += ',"data":' + data_json
    if retain and exp_s:
        out += ',"exp":%d' % exp_s
    return out + "}"


def cases():
    """(ns, type, val text, evt, data text, retain, exp, seq, canonical)"""
    out = []
    for ns, t, val, evt, data, retain, exp_s, seq in STATES + EVENTS:
        out.append((ns, t, dumps(val) if t == "state" else None, evt, dumps(data) if data is not None else None,
                    retain, exp_s, seq, 1))
    # a state with no value at all
    out.append(("a/b", "state", None, "", None, False, 0, 8, 1))
    out.append(("a/b", "state", None, "", None, True, 90, 8, 1))
    for v in VERBATIM_VALUES:
        out.append(("a/b", "state", v, "", None, True, 90, 3, 0))
    # an event whose data text is not Python's compact form
    out.append(("a/b", "event", None, "e", ' { "a" : [ 1 ] } ', False, 0, 3, 0))
    return out


# JSON texts the board takes or refuses: (text, python_takes, board_takes, rule)
# rule: "" = the two agree; otherwise the name of the rule of the board that makes it differ (kBusJsonRules below)
RULES = {
    "nan_inf": "NaN, Infinity and -Infinity are not JSON; Python's json takes them",
    "lone_surrogate": "a \\u escape of one surrogate half is not a character; Python's json takes it",
    "depth": "containers nest at most 8 deep; Python's json takes more",
    "bigint": "an integer of more than 4,300 digits: Python's json refuses it (a limit of its int conversion), the board takes it by the grammar",
    "range": "a number is read by its grammar; 1e999 is in range of nothing and Python reads it as infinity (both take it)",
}
VALID_TEXTS = [
    ("0", ""), ("-0", ""), ("1", ""), ("-1", ""), ("12.5", ""), ("1e5", ""), ("1E+5", ""), ("1e-5", ""), ("0.0", ""),
    ("true", ""), ("false", ""), ("null", ""), ('""', ""), ('"a"', ""), ('"\\u00e9"', ""), ('"\\ud83d\\ude00"', ""),
    ('"\\/"', ""), ('"\\b\\f\\n\\r\\t\\"\\\\"', ""), ('"\\u0000"', ""), ("[]", ""), ("{}", ""), ("[1]", ""),
    ("[1,2,3]", ""), ('{"a":1}', ""), ('{"a":{"b":[1,{"c":null}]}}', ""), (" [ 1 , 2 ] ", ""), ("\t\n\r 1 \t\n\r", ""),
    ('{"a":1,"a":2}', ""), ("1e999", "range"), ('"\u00e9\u20ac\U0001f600"', ""),
    ("[" * 8 + "]" * 8, ""), ("{" + '"a":{' * 7 + "}" * 8, ""),
    ("[" * 9 + "]" * 9, "depth"), ("[" * 50 + "]" * 50, "depth"), ('{"a":' * 9 + "1" + "}" * 9, "depth"),
    ("NaN", "nan_inf"), ("Infinity", "nan_inf"), ("-Infinity", "nan_inf"), ("[NaN]", "nan_inf"),
    ('"\\ud800"', "lone_surrogate"), ('"\\udc00"', "lone_surrogate"), ('"\\ud83d"', "lone_surrogate"),
    ('"\\ud83dx"', "lone_surrogate"), ('"\\ud83d\\u0041"', "lone_surrogate"), ('"\\ude00\\ud83d"', "lone_surrogate"),
]
# texts the board takes and Python's json.loads refuses
BOARD_ONLY_TEXTS = [("1" + "0" * 4300, "bigint"), ("[" + "9" * 5000 + "]", "bigint")]
INVALID_TEXTS = [
    "", " ", "{", "}", "[", "]", "[1,]", "[,1]", "[1 2]", "[1,,2]", '{"a":1,}', '{"a"}', '{"a":}', '{a:1}', "{'a':1}",
    '{"a":1 "b":2}', '{1:2}', "{,}", '{"a":1}}', "[1]]", "[1] [2]", "1 2", "01", "-", "+1", "1.", ".5", "1e", "1e+", "--1",
    "0x10", "tru", "truee", "True", "nul", "nulll", "undefined", '"abc', 'abc"', '"a\nb"', '"a\tb"', '"\x01"', '"\x1f"',
    '"\\x41"', '"\\u12"', '"\\u12g4"', '"\\"', '"\\', "'a'", "[1,2", '{"a":1', '{"a":[}', "[}", '{"a":1]', "1,2",
    '"a" "b"', "// c\n1", "/* c */ 1", '{"a":1}garbage', "[1]x",
]
RAW_BYTES = [b"[1]", b'"\xc3\xa9"', b'"\xff"', b'"\xc3"', b'"\xc0\xaf"', b'"\xed\xa0\x80"', b'"\xf4\x90\x80\x80"', b'{"a":"\xe2\x82"}',
             b'"\xf0\x9f\x98\x80"', b"\x80", b'["\xe2\x82\xac"]']


def cstr_bytes(b: bytes) -> str:
    out = '"'
    for c in b:
        ch = chr(c)
        if ch == '"':
            out += '\\"'
        elif ch == "\\":
            out += "\\\\"
        elif 32 <= c < 127 and ch != "?":
            out += ch
        else:
            out += "\\%03o" % c
    return out + '"'


def cstr(s: str) -> str:
    return cstr_bytes(s.encode("utf-8"))


def py_takes(text: str) -> int:
    try:
        json.loads(text)
        return 1
    except ValueError:
        return 0


def py_takes_bytes(b: bytes) -> int:
    try:
        json.loads(b.decode("utf-8"))
        return 1
    except ValueError:
        return 0


def opt(s) -> str:
    return "nullptr" if s is None else cstr(s)


def _emit_top(w) -> None:
    w("/*")
    w(" * bus_build_corpus_generated.h -- AUTO-GENERATED. DO NOT HAND-EDIT.")
    w(" *")
    w(" * Generated by python/scripts/gen_bus_build_corpus_header.py; the oracle is Python's json module, composebus's")
    w(" * BusMessage.from_json and composeio.transport_mqtt (_QOS_MAP, RETAIN_BY_TYPE).")
    w(" * Driven by cyd/src/bus_mqtt_build_selftest.cpp.")
    w(" */")
    w("#ifndef BUS_BUILD_CORPUS_GENERATED_H")
    w("#define BUS_BUILD_CORPUS_GENERATED_H")
    w("")
    w("struct BusBuildCase {")
    w("    const char* ns;")
    w("    int is_event;              /* 1 for an event, 0 for a state */")
    w("    const char* val_json;      /* the text handed over, or nullptr */")
    w("    const char* evt;           /* an event's tag ('' for a state) */")
    w("    const char* data_json;     /* the text handed over, or nullptr */")
    w("    int retain;")
    w("    unsigned long expiry_s;")
    w("    unsigned long seq;")
    w("    int canonical;             /* 1: val and data are Python's own compact form, so json.dumps of the whole message is the same bytes */")
    w("    const char* message;       /* the whole message, written here */")
    w("};")
    w("struct BusJsonCase {")
    w("    const char* text;")
    w("    int python_takes;          /* json.loads takes it */")
    w("    int board_takes;           /* bus_json_valid must take it */")
    w("    const char* rule;          /* '' when the two agree, else the rule of the board that makes them differ */")
    w("};")
    w("struct BusRule { const char* name; const char* text; };")
    w("")
    w("static const char* const kBusBuildSrc = %s;" % cstr(SRC))
    w("static const int kBusBuildQosState = %d;" % _QOS_MAP[MessageType.STATE])
    w("static const int kBusBuildQosEvent = %d;" % _QOS_MAP[MessageType.EVENT])
    w("static const int kBusBuildRetainState = %d;" % int(RETAIN_BY_TYPE[MessageType.STATE]))
    w("static const int kBusBuildRetainEvent = %d;" % int(RETAIN_BY_TYPE[MessageType.EVENT]))
    w("static const char* const kBusBuildExpiryKey = %s;" % cstr(EXPIRY_KEY))
    w("")


def _emit_cases(w) -> None:
    cs = cases()
    w("static const BusBuildCase kBusBuildCases[] = {")
    for ns, t, val_json, evt, data_json, retain, exp_s, seq, canon in cs:
        msg = message((ns, t, val_json, evt, data_json, retain, exp_s, seq))
        body = json.loads(msg)
        assert body["ns"] == ns and body["type"] == t and body["seq"] == seq
        if canon:
            d = {"ns": ns, "type": t, "src": SRC, "scope": "global", "seq": seq}
            if val_json is not None:
                d["val"] = json.loads(val_json)
            if t == "event":
                d["evt"] = evt
                if data_json is not None:
                    d["data"] = json.loads(data_json)
            if retain and exp_s:
                d["exp"] = exp_s
            assert dumps(d) == msg, (dumps(d), msg)
        w("    {%s, %d, %s, %s, %s, %d, %dul, %dul, %d, %s}," % (
            cstr(ns), 1 if t == "event" else 0, opt(val_json), cstr(evt), opt(data_json), 1 if retain else 0, exp_s, seq,
            canon, cstr(msg)))
    w("};")
    w("static const int kBusBuildCaseCount = %d;" % len(cs))
    w("")


# ---- messages the board READS: what its reader must take for the sender, the type, the scope and the name ----
# Each is written by Python's own json.dumps from a dict (the message as composebus.BusMessage.to_json writes it, in its
# key order, and in other orders), with an envelope key (src, type, ns, scope, val) also inside val or data; what the reader
# must find is what json.loads finds at the top level of the text.
NESTED = {"src": "box-9", "type": "event", "ns": "z/z", "scope": "local", "val": 1, "seq": 77}
READ_VALUES = [
    NESTED,
    [NESTED, [NESTED]],
    {"deep": {"a": [{"src": "usb"}, {"type": "state"}]}},
    {"k": "{\"src\":\"box-8\"}", "}": "]", "q": "say \"src\": \"x\""},
    "{\"src\":\"box-7\",\"type\":\"event\"}",
    "text",
    7,
    None,
]


def _read_messages():
    """(text, expected) pairs: expected is what json.loads finds at the top level for src, type, scope, ns and the val text."""
    from composebus.transport import BusMessage
    out = []
    for v in READ_VALUES:
        for kind in ("state", "heartbeat", "event"):
            msg = BusMessage(namespace="a/b", type=MessageType(kind), value=None if kind == "event" else v, source="box-1",
                             timestamp=1.5, scope="global", sequence=5, event_type="tick" if kind == "event" else "",
                             data={"nested": v} if kind == "event" else {})
            d = msg.to_json()
            orders = [list(d), list(reversed(list(d))), sorted(d), sorted(d, reverse=True)]
            for keys in orders:
                text = dumps({k: d[k] for k in keys})
                top = json.loads(text)
                out.append((text, top))
    # nested keys while the real one is missing, and a duplicate: the top-level one, the last one
    for v in READ_VALUES[:4]:
        out.append((dumps({"ns": "a/b", "val": v}), {"ns": "a/b", "val": v}))
        out.append((dumps({"val": v, "src": "box-1"}), {"val": v, "src": "box-1"}))
    for text in ('{"src":"box-1","val":{"src":"box-9"},"src":"box-2","type":"state"}',
                 '{"type":"event","val":1,"type":"state","src":"box-3"}',
                 '{"s\\u0072c":"box-4","val":{"src":"box-9"}}',
                 '{"val":{"src":"box-9"} , "src" : "box-5" , "type" : "heartbeat" }'):
        out.append((text, json.loads(text)))
    return out


def _emit_read(w) -> None:
    w("struct BusReadCase {")
    w("    const char* text;       /* a message as Python's json.dumps writes it (or by hand, for a duplicate key) */")
    w("    const char* src;       /* what json.loads finds at the top level; nullptr = no src, or not a string */")
    w("    const char* type;")
    w("    const char* scope;")
    w("    const char* ns;")
    w("    int val_kind;          /* 0 none, 1 string, 2 object or array (val_text is its text), 3 other */")
    w("    const char* val_text;  /* the text of a string value, or of an object or array in Python's compact form */")
    w("};")
    msgs = _read_messages()
    w("static const BusReadCase kBusReadCases[] = {")
    for text, top in msgs:
        def sv(k):
            v = top.get(k)
            return opt(v if isinstance(v, str) else None)
        v = top.get("val", None)
        if "val" not in top:
            kind, vt = 0, None
        elif isinstance(v, str):
            kind, vt = 1, v
        elif isinstance(v, (dict, list)):
            kind, vt = 2, dumps(v)
        else:
            kind, vt = 3, None
        w("    {%s, %s, %s, %s, %s, %d, %s}," % (cstr(text), sv("src"), sv("type"), sv("scope"), sv("ns"), kind, opt(vt)))
    w("};")
    w("static const int kBusReadCaseCount = %d;" % len(msgs))
    w("")


def _emit_json(w) -> None:
    w("static const BusRule kBusJsonRules[] = {")
    for k, v in RULES.items():
        w("    {%s, %s}," % (cstr(k), cstr(v)))
    w("};")
    w("static const int kBusJsonRuleCount = %d;" % len(RULES))
    w("")
    w("static const BusJsonCase kBusJsonCases[] = {")
    n = 0
    for t, rule in VALID_TEXTS:
        takes = py_takes(t)
        assert takes == 1, t
        w("    {%s, 1, %d, %s}," % (cstr(t), 0 if rule in ("nan_inf", "lone_surrogate", "depth") else 1, cstr(rule)))
        n += 1
    for t, rule in BOARD_ONLY_TEXTS:
        assert py_takes(t) == 0, t[:20]
        w("    {%s, 0, 1, %s}," % (cstr(t), cstr(rule)))
        n += 1
    for t in INVALID_TEXTS:
        assert py_takes(t) == 0, t
        w("    {%s, 0, 0, \"\"}," % cstr(t))
        n += 1
    for b in RAW_BYTES:
        takes = py_takes_bytes(b)
        w("    {%s, %d, %d, \"\"}," % (cstr_bytes(b), takes, takes))
        n += 1
    w("};")
    w("static const int kBusJsonCaseCount = %d;" % n)
    w("")
    w("#endif /* BUS_BUILD_CORPUS_GENERATED_H */")
    w("")


def main() -> int:
    L = []
    _emit_top(L.append)
    _emit_cases(L.append)
    _emit_read(L.append)
    _emit_json(L.append)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(L))
    texts = len(VALID_TEXTS) + len(BOARD_ONLY_TEXTS) + len(INVALID_TEXTS) + len(RAW_BYTES)
    print("wrote %s (%d publish cases, %d json texts)" % (OUT, len(cases()), texts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
