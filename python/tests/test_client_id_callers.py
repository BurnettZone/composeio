"""The three firmware programs that build an MQTT client id keep their guards.

The host tests of firmware/reactive_core cannot see the call lines of the
three programs (they are Arduino code).  This test reads their source and
checks the parts that keep a board's id and its messages whole:

  * the client id prefix is ONE named constant per file, used by the call to
    client_id_build() and by the static_assert on the buffer, with the assert
    reading "buffer >= prefix + 12 digits + end";
  * the two programs that publish the bus "state" message size their payload
    buffer with STATE_PAYLOAD_CAP (state_json.h), measure before they write,
    never send a text that does not fit, and pass PubSubClient the length the
    serializer wrote, never a larger one.

It is a check of the text, not of a board: it does not run the firmware.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "firmware" / "reactive_core" / "src"

# file -> (prefix, buffer name)
CALLERS = {
    "controller_main.cpp": ("cio-ctrl-", "moduleId"),
    "main.cpp": ("cio-react-", "moduleId"),
    "fingerprint_bringup_main.cpp": ("cio-fp-s3-", "clientId"),
}


def _text(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def _publisher_bodies(text: str, names: list[str]) -> dict[str, str]:
    out = {}
    for n in names:
        m = re.search(r"static void %s\([^)]*\) \{(.*?)\n\}\n" % n, text, re.S)
        assert m, "function %s not found" % n
        out[n] = m.group(1)
    return out


def test_prefix_is_one_constant_used_by_assert_and_call():
    for name, (prefix, buf) in CALLERS.items():
        t = _text(name)
        decl = re.findall(r'static const char CLIENT_ID_PREFIX\[\] = "([^"]*)";', t)
        assert decl == [prefix], "%s: one CLIENT_ID_PREFIX = %r expected, found %r" % (name, prefix, decl)
        # the call names the constant, never a literal
        calls = re.findall(r"client_id_build\(([^;]*?)ESP\.getEfuseMac\(\)\)", t)
        assert len(calls) == 1, "%s: one client_id_build call expected" % name
        assert re.match(r"\s*%s,\s*sizeof\(%s\),\s*CLIENT_ID_PREFIX,\s*$" % (buf, buf), calls[0]), \
            "%s: the call must pass %s, sizeof(%s) and CLIENT_ID_PREFIX" % (name, buf, buf)
        # the assert: buffer holds prefix (with its end) + 12 digits, and the id is within the limit
        m = re.search(r"static_assert\(([^;]*?),\s*\"%s must hold" % buf, t, re.S)
        assert m, "%s: no static_assert on %s" % (name, buf)
        cond = re.sub(r"\s+", " ", m.group(1))
        assert ("sizeof(%s) >= sizeof(CLIENT_ID_PREFIX) + 12" % buf) in cond, "%s: assert must read buffer >= prefix + 12" % name
        assert "sizeof(CLIENT_ID_PREFIX) - 1 + 12 <= CLIENT_ID_MAX_LEN" in cond, "%s: assert must keep the id within the limit" % name


def test_state_publishers_measure_before_they_write():
    pubs = {
        "controller_main.cpp": ["publishNumber", "publishString"],
        "main.cpp": ["publishState"],
    }
    for name, fns in pubs.items():
        t = _text(name)
        assert '#include "state_json.h"' in t, name
        for fn, body in _publisher_bodies(t, fns).items():
            where = "%s %s" % (name, fn)
            assert "char payload[STATE_PAYLOAD_CAP];" in body, where + ": payload buffer must be STATE_PAYLOAD_CAP"
            assert re.search(r"measureJson\(", body), where + ": must measure first"
            assert "state_json_fits(need, sizeof(payload))" in body, where + ": must test the measure against the buffer"
            assert body.index("measureJson(") < body.index("serializeJson("), where + ": measure before serializing"
            first = body[body.index("measureJson("):]
            assert re.match(r"measureJson\(\w+\);\s*if \(!state_json_fits\(need, sizeof\(payload\)\)\) \{", first), \
                where + ": the measure is tested against the buffer right away"
            assert "const size_t written = serializeJson(" in body, where + ": keep the length written"
            m = re.search(r"mqtt\.publish\(topic, \(const uint8_t\*\)payload, \(unsigned\)written", body)
            assert m, where + ": publish the length written, not strlen and not the buffer size"
            assert "mqtt.publish(topic, payload" not in body, where + ": a publish by strlen is not allowed"
            if fn != "publishNumber":
                assert '"(answer too long)"' in body, where + ": a short valid answer when it does not fit"
            assert "not sent" in body, where + ": a text that still does not fit is not sent (console says so)"
