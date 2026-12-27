"""The check of the camera display's description reader against Python names each difference by the TEXT alone.

cyd/src/mv_core.cpp reads a stream description and must say what composeio.media says, except in two cases that follow from the text
itself (python/scripts/gen_mv_desc_corpus_header.py, classify): a text over 1024 bytes, and a text that repeats a key of more than 95
decoded bytes spelled two ways.  Any other difference is "unexplained" and a failure.  These tests give the classifier made-up answers
of the board, among them a third difference, and see that it is reported.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("gen_mv_desc_corpus_header", REPO / "python" / "scripts" / "gen_mv_desc_corpus_header.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load()
ENV = gen.ENVS[0]


def _word(text: str) -> str:
    return gen.python_answer(text.encode("utf-8"), ENV).word


def classify(text: str, board_word: str) -> str:
    raw = text.encode("utf-8")
    return gen.classify(raw, gen.python_answer(raw, ENV), board_word)


GOOD = gen.dump(gen.desc())
LONG = "a" * 96
LONG_TWO_WAYS = '{"schema":"x","%s":1,"\\u0061%s":2}' % (LONG, LONG[1:])


def test_a_board_that_says_what_python_says_agrees() -> None:
    assert _word(GOOD) == "ok"
    assert classify(GOOD, "ok") == "agree"


def test_the_size_rule_explains_only_a_text_over_1024_bytes_and_only_the_word_unsupported() -> None:
    padded = GOOD[:-1] + " " * (1100 - len(GOOD)) + "}"
    assert len(padded.encode()) > 1024 and _word(padded) == "ok"
    assert classify(padded, "unsupported") == "size"
    assert classify(padded, "bad") == "unexplained"
    short = GOOD[:-1] + " " * (1024 - len(GOOD)) + "}"
    assert len(short.encode()) == 1024
    assert classify(short, "unsupported") == "unexplained"


def test_the_long_key_rule_explains_a_key_of_96_bytes_spelled_two_ways_and_only_that_word() -> None:
    assert _word(LONG_TWO_WAYS) == "bad"
    assert classify(LONG_TWO_WAYS, "unsupported") == "long-key"
    assert classify(LONG_TWO_WAYS, "ok") == "unexplained"
    assert classify(LONG_TWO_WAYS, "gone") == "unexplained"


def test_a_long_key_spelled_three_ways_is_one_difference_by_the_rule() -> None:
    three = '{"schema":"x","%s":1,"\\u0061%s":2,"a\\u0061%s":3}' % (LONG, LONG[1:], LONG[2:])
    assert _word(three) == "bad" and classify(three, "unsupported") == "long-key"
    alike_too = '{"schema":"x","%s":1,"\\u0061%s":2,"%s":3}' % (LONG, LONG[1:], LONG)    # the third is spelled as the first: the board sees it
    assert classify(alike_too, "bad") == "agree" and classify(alike_too, "unsupported") == "unexplained"


def test_a_key_of_95_bytes_and_a_key_with_a_NUL_are_not_explained() -> None:
    short_two_ways = '{"schema":"x","%s":1,"\\u0061%s":2}' % ("a" * 95, "a" * 94)
    assert _word(short_two_ways) == "bad" and classify(short_two_ways, "unsupported") == "unexplained"
    nul_two_ways = '{"schema":"x","a\\u0000":1,"\\u0061\\u0000":2}'
    assert _word(nul_two_ways) == "bad" and classify(nul_two_ways, "unsupported") == "unexplained"
    assert classify(nul_two_ways, "bad") == "agree"


def test_a_made_up_third_difference_is_reported() -> None:
    assert classify(GOOD, "bad") == "unexplained"            # a good text the board refuses
    assert classify(GOOD, "stopped") == "unexplained"
    bad = GOOD.replace('"live":true', '"live":maybe')
    assert _word(bad) == "bad" and classify(bad, "ok") == "unexplained"
