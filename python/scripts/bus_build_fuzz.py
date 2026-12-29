#!/usr/bin/env python3
"""
bus_build_fuzz.py -- random publishes through the board's builder, held against Python's own reader.

    python3 python/scripts/bus_build_fuzz.py PROGRAM [CASES [SEED]]

PROGRAM is the driver built by `pio run -e native_bus_build_fuzz` (cyd/src/bus_build_fuzz_driver.cpp).  Each random publish
(a state or an event, any of the other message types, names, tags and JSON texts good and bad) goes through the driver, and
the answer is sorted:

  * the board built a message: Python's json.loads and composebus.BusMessage.from_json read it back to the same namespace,
    type, value, event tag, data, source, scope and sequence, and `exp` is there exactly when the state is retained with an
    age limit;
  * the board refused: the first rule the publish breaks, worked out here from the rules (cyd/src/bus_mqtt_build.h, the
    order is the one it states), is the one the driver names;
  * a JSON text where Python and the board differ is sorted by the rule of the board that makes them differ: NaN or
    Infinity, a lone surrogate half in a \\u escape, more than 8 containers deep, or an integer of more than 4,300 digits
    (Python's own limit; the board takes it).

Any difference that no rule explains is "unexplained"; the exit code is 1 when there is one.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "python"))
sys.path.insert(0, os.path.join(REPO, "python", "composebus"))

from composebus.transport import BusMessage  # noqa: E402

CODES = {"type": -7, "name": -8, "misplaced": -11, "retain_event": -10, "exp_unretained": -12, "evt": -9, "data": -6,
         "value": -5, "utf8": -2}
DEPTH_MAX = 8
STRUCT = b'{}[],:"\\ \t\n\r-+.eE0123456789tfnul\x01\x1f\x7f\x80\xc3\xff'


def _alt(rng: random.Random, items: list):
    return items[rng.randrange(len(items))]


def rand_text(rng: random.Random) -> str:
    pool = ["a", "b", "z", "0", " ", '"', "\\", "/", "\n", "\t", "\x01", "\x1f", "\x7f", "\u00e9", "\u20ac", "\U0001f600", "\u2028"]
    return "".join(_alt(rng, pool) for _ in range(rng.randrange(0, 12)))


def rand_value(rng: random.Random, depth: int):
    kinds = ["int", "float", "str", "bool", "none"] + (["list", "dict"] if depth < 6 else [])
    k = _alt(rng, kinds)
    if k == "int":
        return rng.choice([0, 1, -1, rng.randrange(-10**9, 10**9), rng.randrange(10**20, 10**30)])
    if k == "float":
        return rng.choice([0.5, -2.25, 1e-7, 1e22, 123456.789, rng.random() * 10 ** rng.randrange(-8, 15)])
    if k == "str":
        return rand_text(rng)
    if k == "bool":
        return rng.random() < 0.5
    if k == "none":
        return None
    if k == "list":
        return [rand_value(rng, depth + 1) for _ in range(rng.randrange(0, 5))]
    return {rand_text(rng): rand_value(rng, depth + 1) for _ in range(rng.randrange(0, 5))}


def render(rng: random.Random, v) -> bytes:
    style = rng.randrange(4)
    if style == 0:
        s = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    elif style == 1:
        s = json.dumps(v)
    elif style == 2:
        s = json.dumps(v, ensure_ascii=False, indent=rng.choice([1, 2, "\t"]))
    else:
        s = json.dumps(v, ensure_ascii=False, separators=(" , ", " : "))
    b = s.encode("utf-8")
    if rng.random() < 0.3:
        b = rng.choice([b"", b" ", b"\n", b"\t "]) + b + rng.choice([b"", b" ", b"\r\n"])
    return b


def mutate(rng: random.Random, b: bytes) -> bytes:
    if not b:
        return bytes([rng.choice(STRUCT)])
    i = rng.randrange(len(b))
    op = rng.randrange(7)
    if op >= 5:
        return _at_closer(rng, b, op == 6)
    if op == 0:
        return b[:i] + b[i + 1:]
    if op == 1:
        return b[:i] + bytes([rng.choice(STRUCT)]) + b[i:]
    if op == 2:
        return b[:i] + bytes([rng.choice(STRUCT)]) + b[i + 1:]
    if op == 3:
        return b[:i]
    return b[:i] + b[i:i + 6] + b[i:]


def _at_closer(rng: random.Random, b: bytes, comma: bool) -> bytes:
    """a comma put in front of a closing bracket (a trailing comma), or a closing bracket taken out"""
    spots = [k for k, c in enumerate(b) if c in b"}]"]
    if not spots:
        return b + b","
    k = rng.choice(spots)
    return b[:k] + b"," + b[k:] if comma else b[:k] + b[k + 1:]


def nested(rng: random.Random) -> bytes:
    n = rng.randrange(6, 12)
    if rng.random() < 0.5:
        return b"[" * n + b"1" + b"]" * n
    return b'{"a":' * n + b"0" + b"}" * n


def special(rng: random.Random) -> bytes:
    pick = rng.randrange(6)
    if pick == 0:
        return _alt(rng, [b"NaN", b"Infinity", b"-Infinity", b"[NaN]", b'{"a":Infinity}'])
    if pick == 1:
        return _alt(rng, [b'"\\ud800"', b'"\\udc00x"', b'"\\ud83d"', b'["\\ud83d\\u0041"]', b'"\\ud83d\\ude00"'])
    if pick == 2:
        return nested(rng)
    if pick == 3:
        return b"1" + b"0" * rng.randrange(4300, 4400)
    if pick == 4:
        return bytes(rng.randrange(1, 256) for _ in range(rng.randrange(1, 8)))
    return _alt(rng, [b"1e999", b'"\\u0000"', b"-0", b"0.0e0", b'{"a":1,"a":2}', b"01", b"1.", b"[,]", b"{,}"])


def rand_json(rng: random.Random) -> bytes:
    r = rng.random()
    if r < 0.55:
        return render(rng, rand_value(rng, 0))
    if r < 0.85:
        return mutate(rng, render(rng, rand_value(rng, 0)))
    return special(rng)


def rand_object(rng: random.Random) -> bytes:
    if rng.random() < 0.7:
        return render(rng, {rand_text(rng): rand_value(rng, 1) for _ in range(rng.randrange(0, 4))})
    return rand_json(rng)


def rand_name(rng: random.Random) -> bytes | None:
    r = rng.random()
    if r < 0.02:
        return None
    if r < 0.05:
        return b""
    if r < 0.12:
        return ("n" * rng.randrange(90, 100)).encode()
    if r < 0.14:
        return b"caf\xc3"
    if r < 0.30:
        return rand_text(rng).replace("\x00", "").encode() or b"x"
    return ("a/" + "".join(rng.choice("abc/_0") for _ in range(rng.randrange(1, 20)))).encode()


def rand_evt(rng: random.Random) -> bytes | None:
    r = rng.random()
    if r < 0.05:
        return None
    if r < 0.10:
        return b""
    if r < 0.18:
        return ("e" * rng.randrange(22, 27)).encode()
    if r < 0.20:
        return b"\xff"
    return rand_text(rng).replace("\x00", "")[:8].encode() or b"e"


def rand_case(rng: random.Random) -> dict:
    t = rng.choice([0] * 8 + [1] * 8 + [2, 4, 8, 9, 15])
    ev = t == 1
    retain = int(rng.random() < 0.5) if not ev else int(rng.random() < 0.05)
    expiry = rng.choice([90, 600, rng.randrange(1, 2**32)]) if retain and rng.random() < 0.7 else 0
    if rng.random() < 0.05:
        expiry = rng.randrange(1, 100)           # an age limit on a message that may not be retained
    c = {"type": t, "retain": retain, "expiry": expiry, "seq": rng.randrange(0, 2**32), "ns": rand_name(rng),
         "src": rng.choice([b"iwbox", b"iwbox", b"iwbox", b"", b"s\xc3\xa9", b"\xff", b'q"s'])}
    c["val"] = rand_json(rng) if rng.random() < 0.8 else None
    c["evt"] = rand_evt(rng) if rng.random() < 0.8 else None
    c["data"] = rand_object(rng) if rng.random() < 0.7 else None
    if rng.random() < 0.9:                       # nearly all put the fields where the type wants them
        if ev:
            c["val"] = None
        else:
            c["evt"] = c["data"] = None
    return c


def line_of(c: dict) -> str:
    def h(b):
        return "-" if b is None else "x" + b.hex()
    return "%d %d %d %d %s %s %s %s %s" % (c["type"], c["retain"], c["expiry"], c["seq"], h(c["ns"]), h(c["val"]), h(c["evt"]),
                                            h(c["data"]), h(c["src"]))


# ---- the oracle: Python's json, and the rules written out ----

def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)
    elif isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _strings(x)


def _depth(v) -> int:
    if isinstance(v, list):
        return 1 + max([_depth(x) for x in v] or [0])
    if isinstance(v, dict):
        return 1 + max([_depth(x) for x in v.values()] or [0])
    return 0


def _refuse_constant(name):
    raise ValueError("constant " + name)


def judge_json(b: bytes) -> tuple[bool, str]:
    """(does the board take this text, the class: 'agree' or the rule of the board that makes it differ from Python)"""
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return False, "agree"
    try:
        v = json.loads(s)
    except ValueError as e:
        digits = "digits" in str(e) and "limit" in str(e)
        return (True, "bigint") if digits else (False, "agree")
    try:
        json.loads(s, parse_constant=_refuse_constant)
    except ValueError:
        return False, "nan_inf"
    if _depth(v) > DEPTH_MAX:
        return False, "depth"
    if any(0xD800 <= ord(ch) <= 0xDFFF for t in _strings(v) for ch in t):
        return False, "lone_surrogate"
    return True, "agree"


def _is_object(b: bytes) -> bool:
    return b.strip(b" \t\n\r")[:1] == b"{"


def first_rule(c: dict, classes: Counter) -> str | None:
    t, ns = c["type"], c["ns"]
    if t not in (0, 1):
        return "type"
    if ns is None or not 0 < len(ns) < 96:
        return "name"
    ev = t == 1
    if (c["val"] is not None) if ev else (c["evt"] is not None or c["data"] is not None):
        return "misplaced"
    if (ev and c["retain"]) or (c["expiry"] and not c["retain"]):
        return "retain_event" if ev and c["retain"] else "exp_unretained"
    return _field_rule(c, ev, classes)


def _field_rule(c: dict, ev: bool, classes: Counter) -> str | None:
    if ev:
        e = c["evt"]
        if e is None or not 0 < len(e) < 24:
            return "evt"
        if c["data"] is not None:
            return _json_rule(c["data"], "data", classes, True)
    elif c["val"] is not None:
        return _json_rule(c["val"], "value", classes, False)
    return None


def _json_rule(b: bytes, rule: str, classes: Counter, obj: bool) -> str | None:
    takes, cls = judge_json(b)
    if cls != "agree":
        classes["json:" + cls] += 1
    if takes and obj and not _is_object(b):
        return rule
    return None if takes else rule


def utf8_ok(*parts) -> bool:
    for p in parts:
        if p is not None:
            try:
                p.decode("utf-8")
            except UnicodeDecodeError:
                return False
    return True


def check_message(c: dict, msg: bytes) -> str | None:
    """None when Python reads the message back as the publish; else what differs"""
    sys.set_int_max_str_digits(0)                # the one limit of Python's that the board does not have (rule bigint)
    try:
        return _compare(c, msg)
    finally:
        sys.set_int_max_str_digits(4300)


def _compare(c: dict, msg: bytes) -> str | None:
    d = json.loads(msg.decode("utf-8"))
    m = BusMessage.from_json(d)
    ns, src = c["ns"].decode(), c["src"].decode()
    if (m.namespace, m.source, m.scope, m.sequence) != (ns, src, "global", c["seq"]):
        return "envelope"
    if m.type.value != ("event" if c["type"] == 1 else "state"):
        return "type"
    if c["type"] == 1:
        if m.event_type != c["evt"].decode() or m.data != (json.loads(c["data"]) if c["data"] is not None else {}):
            return "evt/data"
    elif (c["val"] is not None and m.value != json.loads(c["val"])) or ("val" in d) != (c["val"] is not None):
        return "val"
    want_exp = bool(c["retain"] and c["expiry"])
    if ("exp" in d) != want_exp or (want_exp and d["exp"] != c["expiry"]):
        return "exp"
    return None


def judge(c: dict, answer: str, classes: Counter) -> str | None:
    """None when the answer is explained, else a description of the difference"""
    rule = first_rule(c, classes)
    if rule is None and not utf8_ok(c["ns"], c["evt"], c["src"]):
        rule = "utf8"
    if answer.startswith("ERR"):
        got = int(answer.split()[1])
        classes["rule:" + str(rule)] += 1
        return None if rule is not None and CODES[rule] == got else "refused %d, expected %s" % (got, rule)
    if rule is not None:
        return "built a message, expected a refusal for %s" % rule
    classes["rule:none"] += 1
    msg = bytes.fromhex(answer.split("x", 1)[1])
    try:
        bad = check_message(c, msg)
    except (ValueError, KeyError) as e:
        bad = "python could not read it: %s" % e
    return bad


def main(argv: list[str]) -> int:
    program = argv[1]
    cases = int(argv[2]) if len(argv) > 2 else 200000
    seed = int(argv[3]) if len(argv) > 3 else 20261228
    rng = random.Random(seed)
    batch = [rand_case(rng) for _ in range(cases)]
    out = subprocess.run([program], input="\n".join(line_of(c) for c in batch) + "\n", capture_output=True, text=True, timeout=3600)
    answers = out.stdout.splitlines()
    if out.returncode != 0 or len(answers) != cases:
        print("driver failed: exit %d, %d answers for %d cases" % (out.returncode, len(answers), cases))
        return 2
    classes: Counter = Counter()
    unexplained = []
    for c, a in zip(batch, answers):
        classes["built" if a.startswith("OK") else "refused"] += 1
        why = judge(c, a, classes)
        if why:
            unexplained.append((why, c))
    print("seed %d, %d publishes" % (seed, cases))
    for k in sorted(classes):
        print("  %-24s %d" % (k, classes[k]))
    print("  unexplained              %d" % len(unexplained))
    for why, c in unexplained[:10]:
        print("   ", why, line_of(c)[:200])
    return 1 if unexplained else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
