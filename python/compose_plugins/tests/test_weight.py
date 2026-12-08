"""The weight of a message of a child: one budget, in the unit that memory is paid in.

``weight`` is an estimate of the decoded memory of a message, ``structure_count`` a count of four
bytes of a line, and ``too_heavy_unparsed`` the first check, on a line that is not parsed. The
numbers of the budget are written here, not read from the code."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading

import pytest

from compose_plugins import weight as W

BUDGET = 64 * 1024


#: ``tracemalloc`` counts the allocations of every thread of the process, so a number taken in the
#: test process can include another test's daemon thread. The measures that need an exact number run
#: in a child process with one thread: the line goes in on stdin, one integer comes out.
_CHILD = """
import gc, json, sys, tracemalloc
from compose_plugins import weight as W
mode = sys.argv[1]
line = sys.stdin.buffer.read()
gc.collect()
tracemalloc.start()
base = tracemalloc.get_traced_memory()[0]
if mode == "held":
    value = json.loads(line)
    gc.collect()
    print(tracemalloc.get_traced_memory()[0] - base)
else:
    {"unparsed": W.too_heavy_unparsed, "digits": W.has_long_digit_run}[mode](line)
    print(tracemalloc.get_traced_memory()[1] - base)
"""


def _traced(mode: str, line: bytes) -> int:
    """The traced bytes of one operation on *line*, measured in a child with no other thread."""
    import compose_plugins
    import composebus
    path = [os.path.dirname(os.path.dirname(os.path.abspath(m.__file__)))
            for m in (compose_plugins, composebus)]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(path + [os.environ.get("PYTHONPATH", "")]))
    done = subprocess.run([sys.executable, "-c", _CHILD, mode], input=line, env=env,
                          capture_output=True, timeout=120)
    assert done.returncode == 0, done.stderr.decode()[-500:]
    return int(done.stdout)


def held(line: bytes) -> "tuple[int, object]":
    """What ``json.loads`` of *line* holds (measured in a child), and the value (parsed here)."""
    return _traced("held", line), json.loads(line)


def test_a_measure_is_not_inflated_by_another_thread_that_allocates():
    """``tracemalloc`` counts the allocations of EVERY thread of the process, and a whole-suite run has
    other tests' daemon threads alive: a measure taken in this process can read the parse plus someone
    else's bytes (once, 288 B over the weight, which sank a commit). So ``held`` measures in a child
    that has no other thread. The same line, measured 12 times beside a thread that allocates and
    frees as fast as it can, must read exactly what it reads alone."""
    line = SHAPES["one text"]
    alone = held(line)[0]
    stop = threading.Event()

    def churn():
        while not stop.is_set():
            [bytearray(64) for _ in range(50)]          # allocated, then freed at once

    thread = threading.Thread(target=churn, daemon=True)
    thread.start()
    try:
        beside = [held(line)[0] for _ in range(12)]
    finally:
        stop.set()
        thread.join(5)
    assert beside == [alone] * 12, (alone, beside)


def listed(item: bytes, size: int) -> bytes:
    return b"[" + b",".join([item] * ((size - 2) // (len(item) + 1))) + b"]"


SHAPES = {                                      # lists, texts, dicts and numbers of 256 KiB
    "{}": listed(b"{}", 256 * 1024), "[]": listed(b"[]", 256 * 1024),
    "floats": listed(b"1.5", 256 * 1024), "ints": listed(b"12345", 256 * 1024),
    "texts": listed(b'"ab"', 256 * 1024), "empty texts": listed(b'""', 256 * 1024),
    "null": listed(b"null", 256 * 1024), "dicts": listed(b'{"a":1}', 256 * 1024),
    "five keys": listed(b'{"a":1,"b":2,"c":3,"d":4,"e":5}', 256 * 1024),
    "one text": b'"' + b"x" * (256 * 1024 - 2) + b'"',
    "wide text": b'"' + b"\\u20ac" * 40_000 + b'"', "astral text": b'"' + b"\\ud83d\\ude00" * 20_000 + b'"',
    "big ints": listed(b"9" * 4000, 240_000), "nested": b"[" * 900 + b"]" * 900,
    "unique keys": b"{" + b",".join(b'"k%d":1' % n for n in range(30_000)) + b"}",
}


def varied(make, size: int = 200_000) -> bytes:
    """A list of ``make(n)`` for n = 0, 1, ... in a line of about *size* bytes."""
    items, total, n = [], 2, 0
    while total < size:
        items.append(make(n))
        total += len(items[-1]) + 1
        n += 1
    return b"[" + b",".join(items) + b"]"


#: the shapes of the sixth review and more, short texts that are not ASCII above all: a short
#: text has no long body to spread its header over, and the header of a text that is not ASCII is
#: the bigger one (72 bytes on Python 3.10 and 3.11, 64 on 3.12 and later)
SHORT = {
    "1-char astral": listed('"\U0001f600"'.encode(), 200_000),
    "1-char euro": listed('"€"'.encode(), 200_000),
    "1-char euro escaped": listed(b'"\\u20ac"', 200_000),
    "2-char euro": varied(lambda n: ('"€%c"' % chr(0x20ac + n % 50)).encode()),
    "2-char astral": varied(lambda n: ('"\U0001f600%c"' % chr(0x1f600 + n % 50)).encode()),
    "3-char euro": varied(lambda n: ('"€€%c"' % chr(0x20ac + n % 50)).encode()),
    "4-char latin1": varied(lambda n: ('"é%03d"' % (n % 1000)).encode()),
    "4-char ascii": varied(lambda n: b'"a%03d"' % (n % 1000)),
    "33-char ascii": varied(lambda n: b'"%033d"' % n),
    "1-char latin1 and euro": varied(lambda n: ('"é"' if n % 2 else '"€"').encode()),
    "dict one unique key": varied(lambda n: b'{"k%d":1000}' % n),
    "dict one unique key, null": varied(lambda n: b'{"k%d":null}' % n),
    "dict one key, empty list": listed(b'{"a":[]}', 200_000),
    "dict one key, one": listed(b'{"a":1}', 200_000),
    "dict 6 unique keys": varied(lambda n: b'{"a%d":1,"b%d":2,"c%d":3,"d%d":4,"e%d":5,"f%d":6}'
                                 % ((n,) * 6)),
    "dict 11 unique keys": varied(lambda n: b"{" + b",".join(
        b'"k%d_%d":1.5' % (n, m) for m in range(11)) + b"}"),
    "dict 43 unique keys": varied(lambda n: b"{" + b",".join(
        b'"k%d_%d":true' % (n, m) for m in range(43)) + b"}"),
    "32-digit ints": varied(lambda n: b"%d" % (10 ** 31 + n)),
    "texts and floats": varied(lambda n: b'["t%d",1.5]' % n),
    "lists of one": listed(b"[1000]", 200_000),
    "lists of five floats": listed(b"[1.5,2.5,3.5,4.5,5.5]", 200_000),
    "nested one key dicts": b'{"a":' * 500 + b"1" + b"}" * 500,
}
SHAPES.update(SHORT)


def allocated(value) -> int:
    """What the objects of *value* take, ``sys.getsizeof`` of each rounded up to the allocator's
    classes of 16 bytes (to 512 bytes): the sum that the allocator hands out, more than the bytes
    that ``tracemalloc`` is asked for."""
    seen, total, left = set(), 0, [value]
    while left:
        one = left.pop()
        if id(one) in seen:
            continue
        seen.add(id(one))
        size = sys.getsizeof(one)
        total += size if size > 512 else (size + 15) // 16 * 16
        if isinstance(one, dict):
            left.extend(one)
            left.extend(one.values())
        elif isinstance(one, list):
            left.extend(one)
    return total


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_the_weight_is_never_below_what_the_parse_holds(shape):
    """The estimate has to be an upper bound on every supported Python, so that the log of the
    bus is bounded by the budget times its length: held / weight is at most 1.0, with no
    allowance, measured by ``tracemalloc`` and by the allocator's own classes."""
    memory, value = held(SHAPES[shape])
    weight = W.weight(value, 10 ** 12)
    assert weight >= memory, (shape, "tracemalloc", memory, weight, round(memory / weight, 3))
    assert weight >= allocated(value), (shape, "allocator", allocated(value), weight)


def short_texts(rng: random.Random, size: int) -> bytes:
    """A list of random texts of 0 to 6 characters of any kind, in a line of about *size*."""
    alphabet = "ab9 é€Ā\U0001f600"
    return varied(lambda n: json.dumps("".join(rng.choice(alphabet) for _ in range(
        rng.randrange(7))), ensure_ascii=bool(n % 3)).encode(), size)


def test_the_weight_is_never_below_what_the_parse_holds_for_random_short_texts_and_dicts():
    rng = random.Random(11)
    for round_ in range(30):
        line = short_texts(rng, 60_000 + 7_000 * round_)
        memory, value = held(line)
        assert W.weight(value, 10 ** 12) >= memory, (round_, memory, W.weight(value, 10 ** 12))
    for round_ in range(30):
        line = varied(lambda n: b"{" + b",".join(
            b'"%s":%s' % (json.dumps("".join(rng.choice("abé€") for _ in range(rng.randrange(1, 5)))
                                     ).encode()[1:-1] + b"%d" % m, rng.choice([b"1", b"null", b'"x"', b"2.5", b"[]"]))
            for m in range(rng.randrange(1, 9))) + b"}", 50_000 + 9_000 * round_)
        memory, value = held(line)
        assert W.weight(value, 10 ** 12) >= memory, (round_, memory, W.weight(value, 10 ** 12))


def test_the_three_shapes_of_the_review_are_far_over_the_budget_and_refused_unparsed_or_after():
    for shape in ("{}", "[]", "floats"):
        _, value = held(SHAPES[shape])
        assert W.weight(value) > BUDGET, shape
    assert W.too_heavy_unparsed(SHAPES["{}"]) and W.too_heavy_unparsed(SHAPES["[]"])
    assert not W.too_heavy_unparsed(SHAPES["one text"])          # a text: the exact weight judges it
    assert W.is_too_heavy("x" * BUDGET) and not W.is_too_heavy("x" * (BUDGET - 100))


def test_a_value_at_the_budget_passes_and_a_little_over_it_does_not():
    over = [{} for _ in range(BUDGET // W.CONTAINER)]
    assert W.is_too_heavy(over)
    assert not W.is_too_heavy(over[: BUDGET // W.CONTAINER - 2])
    assert W.weight(over) > BUDGET


def test_the_count_stops_at_the_budget_so_a_huge_value_costs_no_more_than_a_right_one():
    deep = []
    for _ in range(50_000):                       # no recursion: the walk is a loop
        deep = [deep]
    assert W.is_too_heavy(deep, 1000)
    wide = {str(n): [n] for n in range(200_000)}
    assert W.is_too_heavy(wide) and W.weight(wide, BUDGET) > BUDGET


def test_the_unparsed_count_is_a_lower_bound_of_the_weight_so_it_never_refuses_a_right_line():
    """For random values, texts with brackets, commas and colons in them included: the count of
    four bytes of the line is never above the weight of what the line decodes to. So a line that
    the exact weight accepts is never refused by its count."""
    rng = random.Random(5)
    alphabet = '[]{},:"\\ ab€\U0001f600\n'

    def make(depth: int):
        pick = rng.random()
        if depth > 5 or pick < 0.2:
            return rng.choice([None, True, 1, 1.5, -7, 10 ** 20,
                               "".join(rng.choice(alphabet) for _ in range(rng.randrange(40)))])
        if pick < 0.6:
            return [make(depth + 1) for _ in range(rng.randrange(6))]
        return {"".join(rng.choice(alphabet) for _ in range(rng.randrange(8))): make(depth + 1)
                for _ in range(rng.randrange(6))}

    for _ in range(3000):
        value = make(0)
        line = json.dumps(value, ensure_ascii=rng.random() < 0.5).encode()
        assert W.structure_count(line) <= W.weight(json.loads(line), 10 ** 12), line[:100]


def test_a_line_of_16_mib_of_empty_lists_costs_a_count_not_a_parse():
    line = b'{"val":' + listed(b"[]", 16 * 1024 * 1024 - 20) + b"}"
    assert len(line) <= 16 * 1024 * 1024 and W.too_heavy_unparsed(line)
    peak = _traced("unparsed", line)
    assert peak < 64 * 1024, peak                 # a parse of it holds 358 MB


def test_the_budget_is_the_one_in_the_handoff():
    assert W.MESSAGE_WEIGHT_MAX == BUDGET
    assert (W.CONTAINER, W.DICT_EXTRA, W.ENTRY, W.NUMBER, W.TEXT, W.TEXT_WIDE, W.WIDE) == (
        104, 64, 72, 48, 80, 104, 4)
    assert W.DIGITS_MAX == 32


def test_the_bound_of_the_bus_log_is_true_for_the_shapes_that_were_over_it():
    """1,000 messages of at most 64 KiB decoded hold at most 1,000 x 64 KiB: a message of short
    texts that are not ASCII, sized to the budget by the weight, holds no more than the budget
    (the sixth review measured 1.17 and 1.42 of it)."""
    for shape in ("1-char astral", "1-char euro", "2-char euro", "dict one unique key"):
        value = json.loads(SHAPES[shape])
        while W.weight(value) > BUDGET:
            del value[: max(1, len(value) // 50)]
        memory, _ = held(json.dumps(value).encode())
        assert W.weight(value) <= BUDGET and memory <= BUDGET, (shape, memory, W.weight(value))


def test_the_count_counts_each_of_the_four_bytes_and_each_is_needed_to_refuse_a_line():
    """``[``, ``{``, ``,`` and ``:`` are one each; lines that are over the budget by their count
    with no more than twice the budget of it are over by all four together and by no three."""
    assert [W.structure_count(one) for one in (b"[", b"{", b",", b":", b"x")] == [1, 1, 1, 1, 0]
    assert W.structure_count(b'{"a":[1,2]}') == 4
    many = lambda item, n: b"[" + b",".join([item] * n) + b"]"                    # noqa: E731
    shapes = {"[]": many(b"[]", 40_000), "{}": many(b"{}", 40_000), "floats": many(b"1.5", 70_000),
              "pairs": b"{" + b",".join(b'"k%d":0' % n for n in range(40_000)) + b"}"}
    for name, line in shapes.items():
        assert W.too_heavy_unparsed(line) and BUDGET < W.structure_count(line) < 2 * BUDGET, name
    assert W.too_heavy_unparsed(shapes["pairs"]) and not W.too_heavy_unparsed(b'{"a":1,"b":2}')


def test_dict_keys_are_weighed_whatever_else_in_the_dict_is_small():
    """The keys of a dict are texts that it holds. With keys not weighed, one message of two keys
    of 60 KB each weighs a few hundred bytes and the host bus keeps a thousand of them."""
    big = {"a" * 60_000: 1, "b" * 60_000: 1}
    memory, _ = held(json.dumps(big).encode())
    assert memory > BUDGET and W.is_too_heavy(big) and W.weight(big) >= memory
    assert W.weight({"k" * 1000: None}) > 1000 + W.TEXT and W.weight({"\u20ac" * 1000: None}) > 4000
    assert W.weight({"k" * 1000: None, "j" * 1000: None}) > W.weight({"k" * 1000: None}) + 1000
    assert not W.is_too_heavy({"k": 1, "j": [1, 2]})


def test_the_weight_of_a_text_is_the_worst_storage_of_its_kind():
    """ASCII: its header and a byte a character; any other character: the larger header and four
    bytes a character, however short the text."""
    assert W.weight("") == W.TEXT and W.weight("ab") == W.TEXT + 2
    assert W.weight("é") == W.TEXT_WIDE + 4 and W.weight("\U0001f600") == W.TEXT_WIDE + 4
    assert W.weight("ab€") == W.TEXT_WIDE + 12 and W.TEXT_WIDE > W.TEXT


# --------------------------------------------------------------------------- #
# A run of digits: an int of thousands of digits is a quadratic parse with the GIL held
# --------------------------------------------------------------------------- #
def test_a_run_of_more_than_32_digits_is_refused_before_the_parse_and_32_are_not():
    assert not W.has_long_digit_run(b'{"a": ' + b"9" * 32 + b"}")
    assert W.has_long_digit_run(b'{"a": ' + b"9" * 33 + b"}")
    assert not W.has_long_digit_run(b"1" * 32 + b"x" + b"1" * 32)        # two runs of 32
    assert not W.has_long_digit_run(b"0." + b"1" * 17 + b"e-300")        # a float as repr writes it
    assert W.has_long_digit_run(b'["' + b"7" * 40 + b'"]')               # in a text too: the line is not right
    assert not W.has_long_digit_run(b"")


def test_a_run_of_digits_is_found_wherever_it_lies_in_a_line_even_across_a_chunk():
    """The scan goes through a line a chunk at a time (so that the host's other threads run in
    between); a run across the end of a chunk is found, one of 32 is not."""
    chunk = W.SCAN_CHUNK
    for start in list(range(chunk - 40, chunk + 3)) + [2 * chunk - 34, 2 * chunk - 1, 3 * chunk - 33]:
        line = b" " * start + b"5" * 33 + b" " * (chunk // 2)
        assert W.has_long_digit_run(line), start
        line = b" " * start + b"5" * 32 + b" " * (chunk // 2)
        assert not W.has_long_digit_run(line), start
    assert W.has_long_digit_run(b" " * (5 * chunk) + b"5" * 40)
    assert W.has_long_digit_run(b"5" * 40 + b" " * (5 * chunk))


def test_the_scan_of_a_line_of_16_mib_holds_no_copy_of_it():
    line = b'{"val":"' + b"x" * (16 * 1024 * 1024 - 20) + b'"}'
    assert not W.has_long_digit_run(line)
    peak = _traced("digits", line)
    assert peak < 2 * 1024 * 1024, peak


def test_integers_of_4300_digits_in_a_line_of_16_mib_are_refused_by_the_scan_alone():
    line = b"[" + b",".join([b"9" * 4300] * 3800) + b"]"
    assert len(line) < 16 * 1024 * 1024 and W.structure_count(line) < BUDGET
    assert not W.too_heavy_unparsed(line) and W.has_long_digit_run(line)
