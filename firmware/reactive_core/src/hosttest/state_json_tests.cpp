/*
 * state_json_tests.cpp -- host tests for state_json_write() (state_json.h) with
 * the REAL ArduinoJson (env:native_test takes it as a library).  Called from
 * client_id_tests(), so host_test_main.cpp does not change.  Own counters.
 *
 * A document is built as the three publishers build it: ns, type, val, src,
 * ts, scope, seq.  Every result is either 0 ("do not send") or a text that
 * parses as JSON, is as long as the result says, ends with its end of string,
 * and has every field it should.  A guard byte after the buffer must stay.
 */
#include <ArduinoJson.h>
#include "../state_json.h"

#include <cstdio>
#include <cstring>
#include <string>

static int sj_checks = 0;
static int sj_fail = 0;

#define SCHECK(cond, msg) do {                                              \
    sj_checks++;                                                            \
    if (!(cond)) { sj_fail++; printf("FAIL [state_json] %s (line %d)\n", msg, __LINE__); } \
} while (0)

/* The boards use StaticJsonDocument<192>.  On a 64-bit host the pool slots are
 * bigger, so the host document is 512; the board pool is a compile matter. */
typedef StaticJsonDocument<512> TestDoc;

static const char* const SHORT_TEXT = "(answer too long)";

static std::string text_of(JsonVariantConst v) { const char* c = v.as<const char*>(); return c ? c : "<missing>"; }

/* kind: 0 = val is the text, 1 = val is a number */
static void build(TestDoc& d, const char* ns, const char* text, const char* id, int kind) {
    d["ns"] = ns;
    d["type"] = "state";
    if (kind == 0) d["val"] = text; else d["val"] = 12345.0;
    d["src"] = id;
    d["ts"] = 4294967.295;
    d["scope"] = "global";
    d["seq"] = 4294967295u;
    if (d.overflowed()) { sj_checks++; sj_fail++; printf("FAIL [state_json] the host document overflowed (line %d)\n", __LINE__); }
}

/* One call, every check on the outcome.  Returns the result. */
static size_t one(const char* label, const std::string& ns, const std::string& text, const char* id,
                  int kind, const char* short_val, size_t cap, bool want_sent_whole_or_short) {
    (void)want_sent_whole_or_short;
    TestDoc d;
    build(d, ns.c_str(), text.c_str(), id, kind);
    /* buffer with a guard area after `cap`, filled with 0x55 */
    char area[1024];
    memset(area, 0x55, sizeof area);
    bool used = false;
    const size_t n = state_json_write(d, area, cap, short_val, &used);
    bool guard_ok = true;
    for (size_t i = cap; i < sizeof area; ++i) if ((unsigned char)area[i] != 0x55) guard_ok = false;
    if (!guard_ok) { SCHECK(false, "a byte after the buffer was written"); printf("   (%s)\n", label); }
    if (n == 0) return 0;
    bool ok = n < cap && area[n] == '\0' && strlen(area) == n;
    if (!ok) { SCHECK(false, "result is not the length of the text with its end of string"); printf("   (%s, n=%zu)\n", label, n); return n; }
    DynamicJsonDocument back(1024);
    DeserializationError e = deserializeJson(back, (const char*)area, n);
    if (e) { SCHECK(false, "a sent text is not valid JSON"); printf("   (%s, n=%zu)\n", label, n); return n; }
    bool fields = text_of(back["ns"]) == ns
               && text_of(back["type"]) == "state"
               && text_of(back["src"]) == id
               && text_of(back["scope"]) == "global"
               && back["seq"].as<unsigned long>() == 4294967295ul;
    if (!fields) { SCHECK(false, "ns, type, src, scope or seq is not as put in"); printf("   (%s)\n", label); }
    if (kind == 0) {
        std::string v = text_of(back["val"]);
        bool val_ok = used ? (short_val != nullptr && v == short_val) : (v == text);
        if (!val_ok) { SCHECK(false, "val is not the text, nor the short text when it went in"); printf("   (%s)\n", label); }
    } else {
        if (!(back["val"].as<double>() == 12345.0) || used) { SCHECK(false, "a number's val changed"); printf("   (%s)\n", label); }
    }
    return n;
}

static std::string rep(char c, size_t n) { return std::string(n, c); }

int state_json_tests(int* out_checks) {
    const char* const id31 = "123456789-123456789-123456789-1";   /* 31 bytes */
    const char* const id21 = "cio-ctrl-00005e0053a1";

    /* 1. the reviewer's example: 194 bytes, buffer 264 and 192 */
    {
        std::string ns = "_device/dual-throttle/status";
        std::string val = "bus=maker cached (global; per-device pinned) (UNKNOWN KEY IGNORED)";
        size_t n = one("194", ns, val, id21, 0, SHORT_TEXT, STATE_PAYLOAD_CAP, true);
        SCHECK(n > 0 && n < STATE_PAYLOAD_CAP, "the 194-byte example goes out whole in the firmware's buffer");
        TestDoc d; build(d, ns.c_str(), val.c_str(), id21, 0);
        SCHECK(measureJson(d) > 192, "the example is longer than 192 bytes");
        char b[192];
        size_t m = state_json_write(d, b, sizeof b, SHORT_TEXT);
        SCHECK(m > 0 && m < 192, "in 192 bytes the short answer goes out instead");
        SCHECK(m > 0 && strstr(b, "(answer too long)") != nullptr, "and it is the short answer");
        TestDoc d2; build(d2, ns.c_str(), val.c_str(), id21, 0);
        SCHECK(state_json_write(d2, b, sizeof b, nullptr) == 0, "with no short answer it is 0, not cut");
    }

    /* 2. every name length 1..260, a text answer with a short fallback, and a number */
    for (size_t len = 1; len <= 260; ++len) {
        std::string ns = rep('n', len);
        size_t a = one("name,text", ns, rep('v', 95), id31, 0, SHORT_TEXT, STATE_PAYLOAD_CAP, true);
        size_t b = one("name,number", ns, "", id31, 1, nullptr, STATE_PAYLOAD_CAP, true);
        size_t c = one("name,text,id21", ns, "ok", id21, 0, SHORT_TEXT, STATE_PAYLOAD_CAP, true);
        /* sizes by hand: a text of 95 bytes with the 31-byte id is 72 + len + 95 + 31 + 11 + 10 */
        size_t whole = 72 + len + 95 + 31 + 11 + 10;
        if (whole < STATE_PAYLOAD_CAP) SCHECK(a == whole, "a text that fits goes out whole, with its exact length");
        /* the short answer is 17 bytes: 72 + len + 17 + 31 + 11 + 10 */
        size_t shortn = 72 + len + 17 + 31 + 11 + 10;
        if (whole >= STATE_PAYLOAD_CAP && shortn < STATE_PAYLOAD_CAP) SCHECK(a == shortn, "a text that does not fit goes as the short answer");
        if (shortn >= STATE_PAYLOAD_CAP) SCHECK(a == 0, "a name too long even for the short answer is not sent");
        /* a number: no quotes round "12345", so 72 - 2 + len + 5 + 31 + 11 + 10 */
        size_t numn = 70 + len + 5 + 31 + 11 + 10;
        SCHECK(b == (numn < STATE_PAYLOAD_CAP ? numn : 0), "a number goes out whole with its exact length, or is not sent");
        /* "ok" with the 21-byte id: 72 + len + 2 + 21 + 11 + 10, and the short answer when it does not fit */
        size_t okn = 72 + len + 2 + 21 + 11 + 10;
        SCHECK(c == (okn < STATE_PAYLOAD_CAP ? okn : (72 + len + 17 + 21 + 11 + 10 < STATE_PAYLOAD_CAP ? 72 + len + 17 + 21 + 11 + 10 : 0)),
               "a short text goes out whole; when it does not fit, the short answer; when even that does not fit, 0");
    }

    /* 3. a value full of quotes, and one of backslashes: written longer (escapes) */
    for (int k = 0; k < 2; ++k) {
        const char ch = k == 0 ? '"' : '\\';
        for (size_t vlen = 1; vlen <= 95; ++vlen) {
            std::string val = rep(ch, vlen);
            size_t n = one(k == 0 ? "quotes" : "backslashes", "_device/x/status", val, id31, 0, SHORT_TEXT, STATE_PAYLOAD_CAP, true);
            /* each quote or backslash is written as two bytes */
            size_t whole = 72 + 16 + 2 * vlen + 31 + 11 + 10;
            if (whole < STATE_PAYLOAD_CAP) SCHECK(n == whole, "an escaped text that fits goes out whole");
            else SCHECK(n > 0 && n < STATE_PAYLOAD_CAP, "an escaped text that does not fit goes as the short answer");
        }
        /* the same in the name, in a 192 buffer too */
        for (size_t nlen = 1; nlen <= 130; ++nlen) {
            one("quoted name", rep(ch, nlen), "ok", id21, 0, SHORT_TEXT, STATE_PAYLOAD_CAP, true);
            one("quoted name number", rep(ch, nlen), "", id21, 1, nullptr, 192, true);
        }
    }

    /* 4. buffer sizes: 0, 1, the exact fit, one under (a fresh document each time) */
    {
        TestDoc d0; build(d0, "_device/x/status", "ok", id21, 0);
        const size_t need = measureJson(d0);
        char b[512];
        TestDoc d1; build(d1, "_device/x/status", "ok", id21, 0);
        SCHECK(state_json_write(d1, b, 0, SHORT_TEXT) == 0, "a buffer of 0 bytes: 0");
        TestDoc d2; build(d2, "_device/x/status", "ok", id21, 0);
        SCHECK(state_json_write(d2, b, 1, SHORT_TEXT) == 0, "a buffer of 1 byte: 0");
        TestDoc d3; build(d3, "_device/x/status", "ok", id21, 0);
        SCHECK(state_json_write(d3, b, need, nullptr) == 0, "no room for the end: 0");
        TestDoc d4; build(d4, "_device/x/status", "ok", id21, 0);
        SCHECK(state_json_write(d4, b, need + 1, nullptr) == need, "exact fit with the end: whole");
        TestDoc d5; build(d5, "_device/x/status", "ok", id21, 0);
        SCHECK(state_json_write(d5, nullptr, 512, nullptr) == 0, "no buffer: 0");
    }

    if (out_checks) *out_checks += sj_checks;
    if (sj_fail == 0) printf("   [state_json] %d checks, 0 failed\n", sj_checks);
    else printf("   [state_json] %d checks, %d FAILED\n", sj_checks, sj_fail);
    return sj_fail;
}
