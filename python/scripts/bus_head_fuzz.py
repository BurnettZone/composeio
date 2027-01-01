#!/usr/bin/env python3
"""
bus_head_fuzz.py -- random messages through the board's field finder, held against Python's own reader.

    python3 python/scripts/bus_head_fuzz.py PROGRAM [CASES [SEED]]

PROGRAM is the driver built by `pio run -e native_bus_head_fuzz` (cyd/src/bus_head_fuzz_driver.cpp).  The finder
(bus_json_value in cyd/src/bus_mqtt_json.h) gives the place of the value of src, type, scope, ns and val.  A message here is
built from its top-level entries, so every place is known; the values are random JSON (nesting, strings with braces, quotes,
backslashes and the names of the envelope keys, escapes, numbers), keys are written plain or with escapes, an envelope key
sometimes stands twice, and white space sits between the tokens.  Each text is also cut at a random length.

  * the whole text: the finder points at the last top-level entry whose key json.loads decodes to the word asked for, and the
    entry's own text read by json.loads is what json.loads finds at that key (so the construction is checked against Python);
  * a text that is not an object: no key is found;
  * a cut text: Python refuses it; the finder answers from what stands before the cut: the last top-level entry whose key and
    colon are whole (the class "cut");
  * a text nested deeper than Python's recursion allows: Python refuses it, the finder answers as built (the class
    "python_recursion");
  * the reader this change replaces (the first match anywhere) against the finder, on a text with no envelope key inside a value,
    no envelope key twice, no key written with an escape and no new line or return as white space: the same answer; any other
    difference is put in the class of what makes it (nested, duplicate, escaped, newline).

Any difference that no class explains is "unexplained"; the exit code is 1 when there is one.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
from collections import Counter

ENV = ("src", "type", "scope", "ns", "val")
POOL = ['a', 'b', ' ', ',', ':', '{', '}', '[', ']', '"', '\\', '/', 'src', 'type', 'ns', 'scope', 'val', '\n', '\u00e9', '\U0001f600', '\x01']
KEYS_PLAIN = list(ENV) + ["seq", "exp", "evt", "data", "x", "srcx", "sr", "Src", "src ", "", " "]
ESCAPED = {"src": ['s\\u0072c', '\\u0073\\u0072\\u0063', 'sr\\u0063', '\\u0053rc'], "type": ['t\\u0079pe', 'ty\\u0070e'],
           "ns": ['\\u006es', 'n\\u0073'], "scope": ['sc\\u006fpe'], "val": ['v\\u0061l', '\\u0076\\u0061\\u006c']}
SEPS = [(",", ":"), (", ", ": "), (",\t", ":\t"), (",", " : ")]
SEPS_NL = [(",\n", ":\r"), (",\r\n", ":\n")]


class Gen:
    def __init__(self, rng: random.Random):
        self.rng = rng
        self.nested = self.dup = self.escaped = self.newline = False

    def text(self) -> str:
        return "".join(self.rng.choice(POOL) for _ in range(self.rng.randrange(0, 9)))

    def value(self, depth: int):
        r = self.rng.randrange(7 if depth < 4 else 5)
        if r == 0:
            return self.text()
        if r == 1:
            return self.rng.choice([0, 1, -5, 2.5, 1e20, 123456789])
        if r in (2, 3, 4):
            return self.rng.choice([True, False, None, "x"])
        if r == 5:
            return [self.value(depth + 1) for _ in range(self.rng.randrange(0, 4))]
        return self.obj(depth + 1)

    def obj(self, depth: int) -> dict:
        d = {}
        for _ in range(self.rng.randrange(0, 4)):
            k = self.rng.choice(KEYS_PLAIN)
            self.nested = self.nested or k in ENV
            d[k] = self.value(depth)
        return d

    def dump(self, v) -> str:
        sep = self.rng.choice(SEPS_NL) if self.rng.randrange(12) == 0 else self.rng.choice(SEPS)
        self.newline = self.newline or "\n" in sep[0] + sep[1] or "\r" in sep[0] + sep[1]
        return json.dumps(v, ensure_ascii=self.rng.random() < 0.5, separators=sep)

    def ws(self) -> str:
        if self.rng.randrange(8):
            return ""
        w = self.rng.choice([" ", "\t", "  ", "\n", "\r\n"])
        self.newline = self.newline or w.strip("\t ") != ""
        return w

    def key_literal(self) -> str:
        k = self.rng.choice(KEYS_PLAIN)
        if k in ESCAPED and self.rng.randrange(6) == 0:
            self.escaped = True
            return '"' + self.rng.choice(ESCAPED[k]) + '"'
        return json.dumps(k)


def nbytes(s: str) -> int:
    return len(s.encode("utf-8"))


def build_object(g: Gen) -> tuple[str, list]:
    """(text, entries); an entry is (decoded key, key literal start, colon position, value start, value end, value text)"""
    parts = ["{" + g.ws()]
    entries = []
    n = g.rng.randrange(0, 9)
    for i in range(n):
        if i:
            parts.append(g.ws() + "," + g.ws())
        pos = nbytes("".join(parts))
        lit = g.key_literal()
        w1 = g.ws()
        w2 = g.ws()
        vt = g.dump(g.value(0))
        colon = pos + nbytes(lit) + nbytes(w1)
        parts.append(lit + w1 + ":" + w2 + vt)
        start = colon + 1 + nbytes(w2)
        entries.append((json.loads(lit), pos, colon, start, start + nbytes(vt), vt))
    parts.append(g.ws() + "}")
    seen = [e[0] for e in entries if e[0] in ENV]
    g.dup = len(seen) != len(set(seen))
    return "".join(parts), entries


def deep_object(g: Gen) -> tuple[str, list]:
    n = g.rng.randrange(1100, 30000)
    inner = ("[" * n) + ("]" * n)
    prefix = '{"val":'
    text = prefix + inner + ',"src":"top"}'
    entries = [("val", 1, 6, 7, 7 + len(inner), inner), ("src", 8 + len(inner), 8 + len(inner) + 5, 8 + len(inner) + 6, 0, '"top"')]
    return text, entries


def expected(entries: list, key: str, cut: int | None) -> int:
    """where the finder must point: the last entry for `key` with its colon before the cut; -1 for none"""
    at = -1
    for k, _pos, colon, vstart, _vend, _vt in entries:
        if k == key and (cut is None or colon < cut):
            at = vstart if cut is None else min(vstart, cut)
    return at


def entry_matches(top: dict, entries: list, key: str) -> bool:
    """what json.loads found at `key` is what json.loads finds in the text of the last entry of that key"""
    if (key in top) != (expected(entries, key, None) >= 0):
        return False
    return key not in top or top[key] == json.loads(next(e[5] for e in reversed(entries) if e[0] == key))


def oracle_ok(text: str, entries: list, classes: Counter) -> bool:
    """the construction agrees with Python for the whole text; a text nested deeper than Python reads is counted and not held"""
    try:
        top = json.loads(text)
        return all(entry_matches(top, entries, key) for key in ENV)
    except RecursionError:
        classes["python_recursion"] += 1
        return True


def make_case(rng: random.Random, i: int) -> tuple[str, list, str, Gen]:
    """(text, entries, kind, gen); kind: whole, cut, array (not an object), deep"""
    g = Gen(rng)
    if i % 50 == 49:
        text, entries = deep_object(g)
        return text, entries, "deep", g
    if i % 25 == 24:
        return g.ws() + g.dump([g.value(0)]), [], "array", g
    text, entries = build_object(g)
    if i % 2:
        return text[:rng.randrange(0, len(text) + 1)], entries, "cut", g
    return text, entries, "whole", g


def judge(case: tuple, answer: list, classes: Counter) -> list:
    """what differs from the built answer, and the classes of the differences from main's reader; case is (text, entries, kind, gen)"""
    text, entries, kind, g = case
    bad = []
    cut = nbytes(text) if kind == "cut" else None
    for i, key in enumerate(ENV):
        want = -1 if kind == "array" else expected(entries, key, cut)
        if answer[i] != want:
            bad.append("%s: finder %d, built %d" % (key, answer[i], want))
        if answer[5 + i] != answer[i]:
            why = compare_class(g)
            classes[why] += 1
            if why == "main_differs_unexplained":
                bad.append("%s: finder %d, main's reader %d" % (key, answer[i], answer[5 + i]))
    if not bad and answer[:5] == answer[5:] and compare_class(g) == "main_differs_unexplained":
        classes["same_as_main_no_nested_dup_escape_newline"] += 1
    return bad


def compare_class(g: Gen) -> str:
    for name in ("nested", "dup", "escaped", "newline"):
        if getattr(g, name):
            return "main_differs_" + name
    return "main_differs_unexplained"


def main(argv: list[str]) -> int:
    program = argv[1]
    cases = int(argv[2]) if len(argv) > 2 else 200000
    seed = int(argv[3]) if len(argv) > 3 else 20261228
    rng = random.Random(seed)
    batch = [make_case(rng, i) for i in range(cases)]
    sys.setrecursionlimit(10000)
    inp = "\n".join(t.encode("utf-8").hex() for t, _e, _k, _g in batch) + "\n"
    out = subprocess.run([program], input=inp, capture_output=True, text=True, timeout=3600)
    lines = out.stdout.splitlines()
    if out.returncode != 0 or len(lines) != cases:
        print("driver failed: exit %d, %d answers for %d cases" % (out.returncode, len(lines), cases))
        return 2
    classes: Counter = Counter()
    unexplained = []
    for (text, entries, kind, g), line in zip(batch, lines):
        classes[kind] += 1
        if kind in ("whole", "deep") and not oracle_ok(text, entries, classes):
            unexplained.append(("the construction differs from json.loads", text))
        bad = judge((text, entries, kind, g), [int(x) for x in line.split()], classes)
        if bad:
            unexplained.append((bad[0], text))
    print("seed %d, %d messages" % (seed, cases))
    for k in sorted(classes):
        print("  %-28s %d" % (k, classes[k]))
    print("  unexplained                  %d" % len(unexplained))
    for why, text in unexplained[:10]:
        print("   ", why, text[:160].encode("unicode_escape").decode())
    return 1 if unexplained else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
