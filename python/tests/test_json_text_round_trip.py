"""A text value goes round the MQTT transport: board to Python and Python to board.

The firmware puts a text value, a namespace and a source name into the JSON message it publishes, and reads the same
out of the messages it receives (cyd/src/bus_json_text.h).  The host test native_mqtt_json checks the C++ against the
corpus baked by python/scripts/gen_json_text_corpus_header.py.  These tests check the other half: the baked messages
are what the Python receiver reads back to the same text, so the corpus the board is held to is one Python agrees with.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _generator():
    spec = importlib.util.spec_from_file_location("gen_json_text_corpus_header",
                                                  REPO / "python" / "scripts" / "gen_json_text_corpus_header.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GEN = _generator()


def _unescape_c(s: str) -> bytes:
    out = bytearray()
    i = 0
    while i < len(s):
        c = s[i]
        if c != "\\":
            out += c.encode("ascii")
            i += 1
        elif s[i + 1] in "\"\\":
            out += s[i + 1].encode()
            i += 2
        else:
            out.append(int(s[i + 1:i + 4], 8))
            i += 4
    return bytes(out)


def _baked_rows():
    text = (REPO / "cyd" / "test" / "json_text_corpus_generated.h").read_text()
    body = text.split("kJsonTextCases[] = {", 1)[1].split("};", 1)[0]
    rows = []
    for line in body.strip().splitlines():
        parts = re.findall(r'"((?:[^"\\]|\\.)*)"', line)
        assert len(parts) == 4, line
        rows.append([_unescape_c(p).decode("utf-8") for p in parts])
    return rows


def test_every_baked_message_is_read_by_the_python_receiver_as_the_text_that_went_in():
    from composebus.transport import BusMessage
    rows = _baked_rows()
    assert len(rows) == len(GEN.TEXTS)
    for text, escaped, ascii_form, message in rows:
        got = BusMessage.from_json(json.loads(message))
        assert got.value == text
        assert got.namespace == GEN.NS and got.source == GEN.SRC and got.sequence == GEN.SEQ
        assert json.loads('"' + escaped + '"') == text
        assert json.loads('"' + ascii_form + '"') == text


def test_the_board_spelling_is_what_json_dumps_writes_without_ascii_escapes():
    for text, escaped, ascii_form, message in _baked_rows():
        assert escaped == json.dumps(text, ensure_ascii=False)[1:-1]
        assert ascii_form == json.dumps(text)[1:-1]
        assert message == GEN.board_message(text)


def test_control_characters_are_never_raw_in_a_board_message():
    for text, escaped, _a, message in _baked_rows():
        for ch in message:
            assert ord(ch) >= 0x20, f"a raw control character in the message for {text!r}"


def test_strict_json_refuses_a_raw_control_character_so_the_board_must_escape_it():
    with pytest.raises(json.JSONDecodeError):
        json.loads('{"val":"a\nb"}')
    with pytest.raises(json.JSONDecodeError):
        json.loads('{"val":"say "hi""}')


def test_the_invalid_byte_strings_are_ones_pythons_own_decoder_refuses():
    for raw in GEN.RAW:
        try:
            raw.decode("utf-8")
            valid = True
        except UnicodeDecodeError:
            valid = False
        text = (REPO / "cyd" / "test" / "json_text_corpus_generated.h").read_text()
        baked = text.split("kJsonRawCases[] = {", 1)[1].split("};", 1)[0]
        row = [l for l in baked.splitlines() if l.strip()][GEN.RAW.index(raw)]
        assert row.rstrip(",}").endswith(" 1" if valid else " 0"), row
