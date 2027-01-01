"""The relay bank's shell: the retain mark, and the wiring of the fail-safe rules.

relay_actuator.cpp decides what a speed does, given where it came from (ArrivalOrigin) and what a lost or returning
link does; the host tests run that decision and the byte-level reader of the RETAIN bit (mqtt_publish_mark.h).  The
shell is compiled for the chip only (controller_main.cpp, retain_tap_client.h), so THESE TESTS READ IT AS TEXT.  They
hold only what no host test can:
  * that the MQTT library reads its socket through the tap, that the tap feeds every byte the library reads and forgets a
    half-read packet when the link is stopped or opened again, and that the speed reaches the actuator through the form
    that takes the mark, unchanged;
  * that the 5-minute rule is wired in: the lock and the task exist before the relays can close anything (or the chip
    restarts), the task calls link_check under the lock, link_up comes after the subscribes, link_seen only while
    connected, begin is called, every call into the actuator holds the lock, and a configuration that arrives after the
    broker closes the connection so that the next connect subscribes to its names.
These tests pin the text of the wiring as it stands, with comments and the text of strings taken out.  A harmless edit
(a renamed lock variable, added braces, a re-indent, a debug print) can turn them red, and they do not catch every wrong
wiring.  Three classes they miss: a wrong number or time (the task looking once an hour, `tick` given a time that is
ahead, `link_seen` stamped ahead); a right call in the wrong place or run too often (`link_up` on every pass, a pin
driven closed at the start, the restart after a failed task skipped); a lock that is named but does not do its job (one
that is never released, or that reports success when it was not taken).  What would catch them is a host build of the
shell against a fake broker, clock and lock.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "firmware" / "reactive_core" / "src"
MAIN = (SRC / "controller_main.cpp").read_text()
TAP = (SRC / "retain_tap_client.h").read_text()


def _body(text: str, signature: str) -> str:
    start = text.index(signature)
    return text[start:text.index("\n    }\n", start)]


def test_the_library_reads_its_socket_through_the_tap():
    assert re.search(r"RetainTapClient\s+tapClient\(\s*espClient\s*\)", MAIN)
    assert re.search(r"PubSubClient\s+mqtt\(\s*tapClient\s*\)", MAIN)


def test_a_speed_reaches_the_actuator_with_its_mark():
    branch = _body(MAIN, "if (g_relay.present() && strcmp(ns, g_relay.ns()) == 0) {")
    assert "tapClient.origin(strlen(topic), length)" in branch
    assert "g_relay.on_arrival(val, millis(), origin)" in branch
    # the form without a mark takes every speed as live; nothing in the shell may call it
    assert "g_relay.on_value(" not in MAIN


def test_the_tap_is_turned_on_where_a_relay_bank_is_configured():
    block = _body(MAIN, "if (g_cfg.relay.present) {")
    assert "tapClient.watch(true)" in block
    assert "void watch(bool on)" in TAP
    # a tap that is not watching answers Unknown, never Live
    assert "return _watch ? _m.origin(topic_len, payload_len) : ArrivalOrigin::Unknown;" in TAP


def test_every_byte_the_library_reads_is_seen_by_the_tap():
    single = _body(TAP, "int read() override {")
    bulk = _body(TAP, "int read(uint8_t* buf, size_t n) override {")
    assert "_watch && b >= 0) _m.feed((uint8_t)b)" in single
    assert "_watch && got > 0) _m.feed(buf, (size_t)got)" in bulk


def test_a_stopped_or_reopened_link_forgets_a_half_read_packet():
    for sig in ("int connect(IPAddress ip, uint16_t port) override",
                "int connect(const char* host, uint16_t port) override",
                "void stop() override"):
        line = TAP[TAP.index(sig):].splitlines()[0]
        assert "_m.reset()" in line, sig


def test_the_tap_changes_nothing_it_forwards():
    for call in ("_c.write(b)", "_c.write(buf, n)", "_c.available()", "_c.peek()", "_c.flush()",
                 "_c.connected()", "_c.stop()", "_c.connect(ip, port)", "_c.connect(host, port)"):
        assert call in TAP, call


# --- the wiring of the fail-safe rules ---------------------------------------------------------------------------

def _strip(text: str) -> str:
    """The code without comments; the text inside string and character literals is dropped (the quotes stay)."""
    out, i, n = [], 0, len(text)
    while i < n:
        two = text[i:i + 2]
        if two == "/*":
            i = text.index("*/", i + 2) + 2
        elif two == "//":
            i = text.index("\n", i)
        elif text[i] in "\"'":
            q = text[i]
            j = i + 1
            while text[j] != q:
                j += 2 if text[j] == "\\" else 1
            out.append(q + q)
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


CODE = _strip(MAIN)


def _code_body(signature: str) -> str:
    """The text between the braces of the function that starts with ``signature`` (comments and strings stripped)."""
    start = CODE.index(signature)
    i = CODE.index("{", start)
    depth, j = 0, i
    while True:
        if CODE[j] == "{":
            depth += 1
        elif CODE[j] == "}":
            depth -= 1
            if depth == 0:
                return CODE[i + 1:j]
        j += 1


# the calls that change the actuator or read what the task also changes; present(), ns() and last_error() are read-only
GUARDED = ("tick", "on_arrival", "link_up", "link_seen", "link_check", "configure", "begin", "set_sink")


def _calls_with_their_scopes(name: str):
    """Every ``g_relay.<name>(`` in the code: (position, [lock held in an enclosing scope], [headers of the scopes])."""
    found = []
    stack = []                     # one entry per open brace: [header text, holds a RelayLock]
    head_from = 0
    i = 0
    while i < len(CODE):
        c = CODE[i]
        if c == "{":
            stack.append([CODE[head_from:i].strip(), False])
            head_from = i + 1
        elif c == "}":
            if stack:
                stack.pop()
            head_from = i + 1
        elif c == ";":
            head_from = i + 1
        else:
            m = re.compile(r"RelayLock\s+\w+\s*\(").match(CODE, i)
            if m and stack:
                stack[-1][1] = True
            m = re.compile(r"g_relay\.(\w+)\(").match(CODE, i)
            if m and m.group(1) == name:
                found.append((i, any(f for _, f in stack), [h for h, _ in stack]))
        i += 1
    return found


def test_every_call_that_changes_the_actuator_holds_the_lock():
    """tick, on_arrival, link_up, link_seen, link_check, configure, begin and set_sink: each under a RelayLock."""
    for name in GUARDED:
        calls = _calls_with_their_scopes(name)
        assert calls, f"g_relay.{name}( is not called in controller_main.cpp"
        for pos, locked, _ in calls:
            line = CODE.count("\n", 0, pos) + 1
            assert locked, f"g_relay.{name}( at code line {line} is called without a RelayLock in scope"


def test_the_task_calls_link_check_only_when_it_has_the_lock():
    task = _code_body("static void relayFailsafeTask(")
    assert "g_relay.link_check(millis())" in task
    assert re.search(r"if\s*\(\s*lk\.ok\s*\)\s*\{[^}]*g_relay\.link_check\(", task), "link_check without `if (lk.ok)`"
    assert "esp_task_wdt_add(nullptr)" in task and "esp_task_wdt_reset()" in task
    assert re.search(r"if\s*\(\s*lk\.ok\s*\)\s*\{[^}]*esp_task_wdt_reset\(\)", task), "the watchdog is fed without the lock"


def test_the_failsafe_task_is_started_and_the_lock_exists_before_the_relays_can_close():
    start = _code_body("static bool startRelayFailsafe(")
    assert "link_loss_off_s <= 0" in start
    assert re.search(r"g_relay_mx\s*=\s*xSemaphoreCreateMutex\(\)", start)
    assert re.search(r"xTaskCreate\(\s*relayFailsafeTask\b", start)
    # a mutex or a task that cannot be created is reported to the caller, which does not go on
    assert len(re.findall(r"return\s+false\s*;", start)) >= 1 and re.search(r"return\s+started\s*;", start)
    apply = _code_body("static void applyConfig(")
    i_start = apply.index("startRelayFailsafe()")
    i_pin = apply.index("pinMode(", apply.index("g_cfg.relay.present"))
    i_conf = apply.index("g_relay.configure(")
    i_begin = apply.index("g_relay.begin(")
    assert i_start < i_pin < i_conf < i_begin, "the task and the lock must exist before any pin is driven, then configure, begin"
    guard = re.search(r"if\s*\(\s*!\s*startRelayFailsafe\(\)\s*\)\s*\{(?P<body>[^}]*)\}", apply)
    assert guard, "a failure of startRelayFailsafe() must be handled"
    body = guard.group("body")
    assert "Serial.print" in body, "the failure is not said on the serial line"
    assert "delay(1000)" in body, "the failure does not wait a second"
    assert "ESP.restart()" in body, "the failure does not restart the chip"
    assert body.index("Serial.print") < body.index("delay(1000)") < body.index("ESP.restart()")
    assert guard.end() <= i_pin, "the failure must be handled before any pin is driven"


def test_begin_is_called_after_configure():
    apply = _code_body("static void applyConfig(")
    assert re.search(r"g_relay\.configure\(&g_cfg\.relay, millis\(\)\);.*g_relay\.begin\(millis\(\)\);", apply, re.S)


def test_link_up_comes_after_the_subscribes_and_only_on_a_connect():
    recon = _code_body("static void reconnectMQTT(")
    ok = recon.index("if (mqtt.connect(moduleId))")
    up = recon.index("g_relay.link_up(millis())")
    subs = [m.start() for m in re.finditer(r"mqtt\.subscribe\(", recon)]
    assert len(subs) >= 4 and ok < min(subs), "the subscribes are in the branch of a successful connect"
    assert up > max(subs), "link_up must come after the last subscribe"
    assert re.match(r"[^{}]*\}\s*\}\s*else\s*\{", recon[up:]), "link_up must be the last thing in the success branch"
    assert not re.search(r"g_relay\.link_up\(", CODE[:CODE.index("static void reconnectMQTT(")]), "link_up elsewhere"


def test_link_seen_only_while_the_broker_connection_is_up():
    calls = _calls_with_their_scopes("link_seen")
    assert len(calls) == 1
    headers = " ".join(calls[0][2])
    assert re.search(r"g_relay\.present\(\)\s*&&\s*mqtt\.connected\(\)|mqtt\.connected\(\)\s*&&\s*g_relay\.present\(\)", headers), headers
    assert "!mqtt.connected()" not in headers and "||" not in headers


def test_a_speed_reaches_the_actuator_with_its_mark_unchanged():
    branch = _code_body("static void mqttCallback(")
    decl = branch.index("const ArrivalOrigin origin = tapClient.origin(strlen(topic), length)")
    call = branch.index("g_relay.on_arrival(val, millis(), origin)")
    between = branch[decl + len("const ArrivalOrigin origin = tapClient.origin(strlen(topic), length)"):call]
    assert decl < call
    assert not re.search(r"\borigin\s*=[^=]", between), "the mark is assigned between reading it and using it"
    assert "const_cast" not in branch, "the mark is cast away"
    assert not re.search(r"(?<![=!<>])=(?!=)\s*ArrivalOrigin::", between), "a mark is assigned between reading it and using it"


def test_a_config_that_arrives_after_the_broker_closes_the_connection():
    """loop(): fetchConfig succeeds late, applyConfig has run: the live connection made without the config's names is
    closed, so that reconnectMQTT subscribes to them and calls link_up as the first connect."""
    loop = _code_body("void loop(")
    m = re.search(r"if\s*\(\s*fetchConfig\(\)\s*\)\s*\{(?P<body>[^}]*)\}", loop)
    assert m, "the late fetch in loop() is gone"
    body = m.group("body")
    assert "applyConfig();" in body
    assert re.search(r"if\s*\(\s*mqtt\.connected\(\)\s*\)\s*mqtt\.disconnect\(\)\s*;", body)
    assert body.index("applyConfig();") < body.index("mqtt.disconnect()")
    # one line with its reason, in the source
    line = [ln for ln in MAIN.splitlines() if "mqtt.disconnect()" in ln]
    assert len(line) == 1
    at = MAIN.index(line[0])
    note = MAIN[:at].rstrip().splitlines()[-1]
    assert "subscribe" in note and "config" in note, "the reason is not written next to the line"
