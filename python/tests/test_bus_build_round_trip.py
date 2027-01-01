"""What a board publishes with BusTransport::publish is read back by Python as what went in.

The firmware writes the message of a publish itself (cyd/src/bus_mqtt_build.h, bus_mqtt_json.h): an object or any JSON value in
`val`, an event with `evt` and `data`, a retained state with an age limit `exp`.  The host test native_bus_build checks the C++
against the corpus baked by python/scripts/gen_bus_build_corpus_header.py.  These tests check the other half: the baked messages
are what the Python reader (json.loads and composebus's BusMessage.from_json) reads as the publish that was meant, and the
baked verdicts on JSON texts are Python's own, so the corpus the board is held to is one Python agrees with.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HEADER = (REPO / "cyd" / "test" / "bus_build_corpus_generated.h").read_text()


def _generator():
    spec = importlib.util.spec_from_file_location("gen_bus_build_corpus_header",
                                                  REPO / "python" / "scripts" / "gen_bus_build_corpus_header.py")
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


_STR = r'"((?:[^"\\]|\\.)*)"'


def _rows(table: str):
    body = HEADER.split(table + "[] = {", 1)[1].split("\n};", 1)[0]
    return [line.strip() for line in body.strip().splitlines()]


def _case_rows():
    rows = []
    for line in _rows("kBusBuildCases"):
        strs = [_unescape_c(x).decode("utf-8") for x in re.findall(_STR, line)]
        nums = re.findall(r"(?<![\w\"])(\d+)(?:ul)?(?=,)", re.sub(_STR, '""', line))
        rows.append((strs, line, nums))
    return rows


def test_every_baked_message_is_read_by_python_as_the_publish_that_was_meant():
    from composebus.transport import BusMessage
    cases = GEN.cases()
    rows = _case_rows()
    assert len(rows) == len(cases) > 40
    for (ns, t, val_json, evt, data_json, retain, exp_s, seq, _canon), (strs, _line, _nums) in zip(cases, rows):
        message = strs[-1]
        d = json.loads(message)
        got = BusMessage.from_json(d)
        assert got.namespace == ns and got.source == GEN.SRC and got.scope == "global" and got.sequence == seq
        assert got.type.value == t
        if val_json is None:
            assert "val" not in d
        else:
            assert got.value == json.loads(val_json)
        if t == "event":
            assert got.event_type == evt
            assert got.data == (json.loads(data_json) if data_json is not None else {})
        assert (GEN.EXPIRY_KEY in d) == bool(retain and exp_s)
        if retain and exp_s:
            assert d[GEN.EXPIRY_KEY] == exp_s


def test_a_canonical_message_is_what_json_dumps_writes_in_the_board_key_order():
    for (ns, t, val_json, evt, data_json, retain, exp_s, seq, canon), (strs, _l, _n) in zip(GEN.cases(), _case_rows()):
        message = strs[-1]
        assert message == GEN.message((ns, t, val_json, evt, data_json, retain, exp_s, seq))
        if canon:
            d = {"ns": ns, "type": t, "src": GEN.SRC, "scope": "global", "seq": seq}
            if val_json is not None:
                d["val"] = json.loads(val_json)
            if t == "event":
                d["evt"] = evt
                if data_json is not None:
                    d["data"] = json.loads(data_json)
            if retain and exp_s:
                d["exp"] = exp_s
            assert message == json.dumps(d, ensure_ascii=False, separators=(",", ":"))


def test_the_key_order_is_the_order_composebus_writes_and_the_envelope_keys_come_before_val_and_data():
    from composebus.transport import BusMessage, MessageType
    python_order = list(BusMessage(namespace="a/b", type=MessageType.EVENT, value=1, source="s", event_type="e", data={"k": 1}).to_json())
    for ns, t, val_json, evt, data_json, retain, exp_s, seq, canon in GEN.cases():
        keys = list(json.loads(GEN.message((ns, t, val_json, evt, data_json, retain, exp_s, seq))))
        assert [k for k in python_order if k in keys] == [k for k in keys if k in python_order], keys
        for k in ("val", "evt", "data"):
            if k in keys:
                assert all(keys.index(e) < keys.index(k) for e in ("ns", "type", "src", "scope", "seq")), keys
        assert keys[-1] == "exp" or "exp" not in keys


def test_the_qos_and_retain_of_the_two_types_are_the_python_transports_own():
    from composebus.transport import MessageType
    from composeio.transport_mqtt import _QOS_MAP, RETAIN_BY_TYPE
    assert re.search(r"kBusBuildQosState = %d;" % _QOS_MAP[MessageType.STATE], HEADER)
    assert re.search(r"kBusBuildQosEvent = %d;" % _QOS_MAP[MessageType.EVENT], HEADER)
    assert re.search(r"kBusBuildRetainState = %d;" % int(RETAIN_BY_TYPE[MessageType.STATE]), HEADER)
    assert re.search(r"kBusBuildRetainEvent = %d;" % int(RETAIN_BY_TYPE[MessageType.EVENT]), HEADER)
    assert RETAIN_BY_TYPE[MessageType.STATE] is True and RETAIN_BY_TYPE[MessageType.EVENT] is False


def test_the_baked_verdicts_on_json_texts_are_pythons_own():
    rows = _rows("kBusJsonCases")
    assert len(rows) >= 100
    for line in rows:
        text = _unescape_c(re.findall(_STR, line)[0])
        python_takes = int(re.search(r",\s*([01]),\s*[01],\s*\"", line).group(1))
        try:
            json.loads(text.decode("utf-8"))
            assert python_takes == 1, line
        except (ValueError, UnicodeDecodeError):
            assert python_takes == 0, line


def test_each_difference_from_python_names_its_rule_and_the_rule_is_listed():
    rules = {k for k, _ in (m for m in re.findall(r'\{"(\w+)", ("(?:[^"\\]|\\.)*")\}', HEADER.split("kBusJsonRules[]", 1)[1].split("};", 1)[0]))}
    assert rules == set(GEN.RULES)
    for line in _rows("kBusJsonCases"):
        m = re.search(r",\s*([01]),\s*([01]),\s*\"(\w*)\"\},?$", line)
        assert m, line
        py, board, rule = int(m.group(1)), int(m.group(2)), m.group(3)
        if py != board:
            assert rule in rules, line
        if rule and rule != "range":
            assert py != board, line


def test_a_canonical_message_has_no_raw_control_character():
    for (_ns, _t, _v, _e, _d, _r, _x, _s, canon), (strs, _l, _n) in zip(GEN.cases(), _case_rows()):
        if canon:
            assert all(ord(ch) >= 0x20 for ch in strs[-1])


def test_the_limits_the_header_states_are_the_ones_the_corpus_holds():
    text = (REPO / "cyd" / "src" / "bus_mqtt_build.h").read_text()
    assert "kBusJsonDepthMax = 8" in text and "[" * 8 + "]" * 8 in "".join(t for t, _r in GEN.VALID_TEXTS)
    assert ("[" * 9 + "]" * 9, "depth") in GEN.VALID_TEXTS
    for rule in GEN.RULES:
        assert any(r == rule for _t, r in GEN.VALID_TEXTS + GEN.BOARD_ONLY_TEXTS), rule
